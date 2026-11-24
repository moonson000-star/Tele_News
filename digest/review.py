"""출근길 음성 Daily Review.

직전 리뷰 이후(없으면 24시간) 보고된 항목을 모아
① LLM(기본: Claude 구독 + 웹 검색)이 '듣기용' 원고 작성
② 코드가 읽기 좋게 다듬기(한자 약어·영문 약어·기호)
③ edge-tts로 음성 생성 → 텔레그램 음성 메시지 + 접이식 대본·원문 링크 발송
Watchlist 이름은 LLM에 보내지 않는다(기존 원칙 유지).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from html import escape
from pathlib import Path

from . import llm

log = logging.getLogger(__name__)
KDAY = "월화수목금토일"

SYSTEM = """너는 한국 투자은행(IB) 뱅커가 출근길 운전 중 '귀로 듣는' 아침 뉴스 브리핑 원고 작가다.
입력은 직전 하루 동안 뱅커에게 보고된 뉴스 항목 목록(번호 n, 보고 시각, 섹션, 헤드라인, 원문 발췌, 우선순위)이다.

[원고 구성] 아래 순서, 해당 내용이 없는 섹션은 통째로 생략한다.
1) 오프닝: "○월 ○일 ○요일 아침 브리핑입니다." + 대상 기간 + "오늘 핵심은 세 가지입니다. 첫째… 둘째… 셋째…"
2) 섹션 브리핑: 딜·ECM → M&A·지배구조 → 자본시장·규제 → 매크로·시장 → 산업·기업.
   섹션 시작마다 "다음은 ○○입니다." 전환 문장. 이슈마다 결론 한 문장 → 핵심 숫자 1~2개 → 배경 → 의미 순서.
   같은 기업·사건의 여러 보도는 하나의 흐름으로 연결한다(예: 오전 보도 → 오후 확정 공시).
3) 밤사이 업데이트: {web_rule}
4) IB 관점 시사점: 반드시 "여기서부터는 해석입니다."로 시작. 주관·자문 기회, 모니터링 포인트 2~3문장.
5) 오늘 체크할 일정: 입력이나 웹 출처에 명시된 일정만. 없으면 생략.
6) 클로징: "다시 정리하면, 첫째… 둘째… 셋째…"로 핵심 세 가지 반복 후 "이상 아침 브리핑이었습니다."

[문장 규칙 — 귀로 듣는 글]
- 경어 구두 브리핑체: "~했습니다", "~입니다", "~로 보입니다". 개조식·명사형 종결(~함, ~임) 금지.
- 한 문장에 정보 하나, 50자 안팎. 두괄식. 대명사 대신 기업명을 다시 말한다.
- 숫자는 반올림해 한글 단위로: "1조 3,946억 원" → "약 1조 4천억 원". 비교는 "1년 전보다 약 4.7배"처럼.
- 약어·기호를 풀어 쓴다: YoY→전년 대비, QoQ→전분기 대비, TP→목표주가, OP→영업이익, 3Q26→2026년 3분기,
  CB→전환사채, EB→교환사채, PEF→사모펀드, 李→이 대통령, 美→미국, 中→중국, 日→일본.
- 괄호, URL, 이모지, 종목코드, 애널리스트 연락처, 각주 번호는 쓰지 않는다. 출처는 "블룸버그에 따르면"처럼 짧게.
- 입력·웹 출처에 없는 사실, 숫자, 일정은 절대 만들지 않는다. 불확실하면 말하지 않는다.
- 분량: 공백 포함 {min_chars}~{max_chars}자 (읽는 데 약 {minutes}분). 문단은 빈 줄로 구분.

[출력] JSON 하나만:
{{"script": "원고 전체", "key_points": ["핵심1", "핵심2", "핵심3"],
  "refs": [원고에서 다룬 항목 번호 n, 중요도순],
  "web_sources": [{{"title": "기사 제목", "url": "주소"}}]}}"""

WEB_RULE_ON = ("웹 검색을 최대 5회 사용해 (a) 간밤 미국 증시 마감과 주요 매크로 지표, (b) 목록 중 가장 중요한 딜 이슈 1~2개의 "
               "후속 보도를 확인한다. 이 섹션은 \"여기부터는 밤사이 웹 검색으로 확인한 내용입니다.\"로 시작하고 매체명을 말한다. "
               "날짜가 최신인지 반드시 확인하고, 확인되지 않으면 이 섹션을 생략한다. 사용한 기사는 web_sources에 넣는다.")
WEB_RULE_OFF = "웹 검색을 할 수 없으므로 이 섹션은 생략한다. web_sources는 빈 목록."

# ---------- 듣기용 다듬기 ----------
HANJA = {"李": "이 대통령", "尹": "윤 전 대통령", "美": "미국", "中": "중국", "日": "일본", "韓": "한국", "北": "북한",
         "英": "영국", "獨": "독일", "佛": "프랑스", "與": "여당", "野": "야당", "靑": "청와대", "伊": "이탈리아", "印": "인도",
         "露": "러시아", "臺": "대만", "對": "대 "}
ABBR = [
    (r"\bYoY\b", "전년 대비"), (r"\bQoQ\b", "전분기 대비"), (r"\bTP\b", "목표주가"), (r"\bOPM\b", "영업이익률"),
    (r"\bOP\b", "영업이익"), (r"\bEPS\b", "주당순이익"), (r"\bPEF\b", "사모펀드"), (r"\bM&A\b", "인수합병"),
    (r"\bCB\b", "전환사채"), (r"\bEB\b", "교환사채"), (r"\bBW\b", "신주인수권부사채"), (r"\bKQ\b", "코스닥"),
    (r"\bKS\b", "코스피"), (r"\bbp\b", "베이시스포인트"), (r"\bP/E\b", "주가수익비율"),
]
QUARTER_RE = re.compile(r"\b([1-4])Q(\d{2})(?:E)?\b")
EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF☀-➿⬀-⯿️]")
SYMBOL_RE = re.compile(r"[■□▶▷►●○◆◇★☆※#*_|~^]+")
CODE_PAREN_RE = re.compile(r"\([^()]*\d{6}[^()]*\)|\([^()]*\.(?:KS|KQ|JP|US)[^()]*\)")


def to_speech(text: str) -> str:
    t = re.sub(r"https?://\S+", "", text)
    t = CODE_PAREN_RE.sub("", t)
    t = QUARTER_RE.sub(lambda m: f"20{m.group(2)}년 {m.group(1)}분기", t)
    for k, v in HANJA.items():
        t = t.replace(k, v)
    for pat, rep in ABBR:
        t = re.sub(pat, rep, t)
    t = EMOJI_RE.sub("", t)
    t = SYMBOL_RE.sub(" ", t)
    t = re.sub(r"\[\d+\]", "", t)            # 각주 번호
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


# ---------- 재료 모으기 ----------
def collect(state: dict, since: datetime, now: datetime) -> list[dict]:
    """보고 기록에서 기간 내 항목을 중복 없이(원문 링크 기준) 중요도순으로."""
    items, seen = [], set()
    for rep in state.get("report_log", []):
        at = datetime.fromisoformat(rep["at"])
        if not (since < at <= now) or rep.get("kind") != "report":
            continue
        for it in rep["items"]:
            if it["link"] in seen:
                continue
            seen.add(it["link"])
            items.append({**it, "at": rep["at"]})
    items.sort(key=lambda x: (-int(x.get("importance", 1)), x["at"]))
    return items[:80]


def from_messages(state: dict, cfg: dict, since: datetime, now: datetime, limit: int = 60) -> list[dict]:
    from .analyze import classify, cluster, first_line

    lo, hi = since.astimezone(UTC).isoformat(), now.astimezone(UTC).isoformat()
    msgs = [m for m in state.get("messages", []) if lo < m["date"] <= hi]
    kept, _ = classify(cluster(msgs), cfg["keywords"], cfg["watchlist"], cfg["channels"])
    rank = {"urgent": 3, "high": 2, "normal": 1}
    return [{"section": "기타", "headline": first_line(c.head["text"]), "importance": rank[c.tier], "tier": c.tier,
             "channels": c.channels, "link": c.head["link"], "url": c.head.get("url", ""),
             "excerpt": re.sub(r"https?://\S+", "", c.head["text"])[:400].strip(), "watch": bool(c.watch),
             "at": datetime.fromisoformat(c.head["date"]).astimezone(now.tzinfo).isoformat()} for c in kept[:limit]]


def build_prompt(items: list[dict], since: datetime, now: datetime) -> str:
    lines = [f"대상 기간: {_fmt(since)} ~ {_fmt(now)} (오늘은 {now.month}월 {now.day}일 {KDAY[now.weekday()]}요일)", ""]
    for n, it in enumerate(items, 1):
        rec = {"n": n, "보고": it["at"][5:16].replace("T", " "), "섹션": it["section"] if it["section"] != "Watchlist" else "기타",
               "헤드라인": it["headline"], "발췌": it["excerpt"][:250], "우선순위": it["tier"]}
        lines.append(json.dumps(rec, ensure_ascii=False))
    return "\n".join(lines)


# ---------- 원고 생성 ----------
def write_script(items: list[dict], since: datetime, now: datetime, cfg: dict, usage: dict | None = None) -> tuple[dict | None, str]:
    rv = cfg.get("review", {})
    minutes = int(rv.get("max_minutes", 10))
    # edge-tts 한국어 기준 대략 분당 290자(공백 포함) — 실제 길이는 생성 후 측정해 속도로 보정
    max_chars = int(minutes * 290 * 0.95)
    min_chars = int(max_chars * 0.75)
    user = build_prompt(items, since, now)
    order = rv.get("engine_order") or ["claude", "gemini", "github"]
    for eng in order:
        try:
            if eng == "claude" and os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
                web = bool(rv.get("web_search", True))
                system = SYSTEM.format(web_rule=WEB_RULE_ON if web else WEB_RULE_OFF, min_chars=min_chars,
                                       max_chars=max_chars, minutes=minutes)
                raw = llm.call_claude(system, user, rv.get("claude_model", "sonnet"), timeout=600,
                                      tools="WebSearch" if web else "")
            elif eng == "gemini" and os.environ.get("GEMINI_API_KEY"):
                system = SYSTEM.format(web_rule=WEB_RULE_OFF, min_chars=min_chars, max_chars=max_chars, minutes=minutes)
                raw = llm.call_gemini(system, user, cfg["llm"].get("gemini_model", "gemini-flash-latest"),
                                      os.environ["GEMINI_API_KEY"], timeout=180,
                                      fallback_model=cfg["llm"].get("gemini_fallback_model"))
            elif eng == "github" and os.environ.get("GITHUB_TOKEN"):
                system = SYSTEM.format(web_rule=WEB_RULE_OFF, min_chars=min_chars, max_chars=max_chars, minutes=minutes)
                raw = llm.call_github(system, user, cfg["llm"].get("github_model", "openai/gpt-4.1-mini"),
                                      os.environ["GITHUB_TOKEN"], timeout=180)
            else:
                continue
            if usage is not None:
                usage[eng] = usage.get(eng, 0) + 1
            data = llm.parse_json(raw)
            if not data or not str(data.get("script", "")).strip():
                raise ValueError("원고 JSON 파싱 실패")
            return data, eng
        except Exception as e:  # noqa: BLE001
            log.warning("Daily Review 원고 %s 실패: %s", eng, llm._redact(str(e))[:300])
    return None, "none"


# ---------- 음성 ----------
def _ffprobe_seconds(path: Path) -> float:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return float(out)
    except (ValueError, OSError, subprocess.SubprocessError):
        return 0.0


def synthesize(text: str, voice: str, rate: str, out_dir: Path) -> Path:
    import edge_tts  # 지연 로드

    mp3 = out_dir / "review.mp3"
    asyncio.run(edge_tts.Communicate(text, voice, rate=rate).save(str(mp3)))
    if shutil.which("ffmpeg"):
        ogg = out_dir / "review.ogg"
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp3), "-c:a", "libopus", "-b:a", "32k",
                        "-ac", "1", str(ogg)], check=True, timeout=180)
        return ogg
    return mp3


def make_audio(text: str, cfg: dict, out_dir: Path) -> tuple[Path, float]:
    """음성 생성. 최대 길이를 넘으면 말하기 속도를 올려 한 번 더 생성."""
    rv = cfg.get("review", {})
    voice = rv.get("voice", "ko-KR-SunHiNeural")
    base = int(str(rv.get("rate", "+5%")).rstrip("%").replace("+", "") or 0)
    limit = int(rv.get("max_minutes", 10)) * 60 + 30
    path = synthesize(text, voice, f"{base:+d}%", out_dir)
    secs = _ffprobe_seconds(path)
    if secs > limit:
        faster = min(base + int((secs / limit - 1) * 100) + 3, base + 25)
        log.info("음성 %.0f초 > 한도 %d초 → 속도 %+d%%로 재생성", secs, limit, faster)
        path = synthesize(text, voice, f"{faster:+d}%", out_dir)
        secs = _ffprobe_seconds(path)
    return path, secs


# ---------- 발송 ----------
def _fmt(d: datetime) -> str:
    return f"{d.month}/{d.day}({KDAY[d.weekday()]}) {d:%H:%M}"


def _chunks(text: str, limit: int = 3500) -> list[str]:
    """문단 단위로 잘라 각 조각이 limit자를 넘지 않게."""
    out, cur = [], ""
    for para in text.split("\n\n"):
        while len(para) > limit:
            out.append(para[:limit])
            para = para[limit:]
        if cur and len(cur) + len(para) + 2 > limit:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        out.append(cur)
    return out


def text_messages(data: dict, items: list[dict], since: datetime, now: datetime, engine: str, secs: float,
                  watch_items: list[dict]) -> list[str]:
    """[머리글·핵심] / [대본(접이식, 길면 여러 개)] / [원문·웹 출처·Watchlist] 메시지 목록."""
    dur = f"{int(secs // 60)}분 {int(secs % 60)}초" if secs else "음성 없음"
    head = [f"📄 <b>Daily Review 대본</b> · {_fmt(now)}",
            f"🕒 {_fmt(since)} ~ {_fmt(now)} · 항목 {len(items)}건 · {dur} · 엔진 {engine}"]
    kp = [str(k) for k in data.get("key_points", [])][:3]
    if kp:
        head += ["", "<b>핵심 세 가지</b>"] + [f"{i}. {escape(k)}" for i, k in enumerate(kp, 1)]
    msgs = ["\n".join(head)]
    msgs += [f"<blockquote expandable>{escape(c)}</blockquote>" for c in _chunks(str(data["script"]))]
    tail: list[str] = []
    refs = [int(r) for r in data.get("refs", []) if str(r).isdigit() and 1 <= int(r) <= len(items)]
    if refs:
        tail += ["🔗 <b>다룬 원문</b>"]
        for n in list(dict.fromkeys(refs))[:12]:
            it = items[n - 1]
            tail.append(f'• {escape(it["headline"][:60])} <a href="{escape(it["link"], quote=True)}">원문</a>')
    web = [w for w in data.get("web_sources", []) if isinstance(w, dict) and str(w.get("url", "")).startswith("http")]
    if web:
        tail += ["", "🌐 <b>웹 검색 출처</b>"]
        tail += [f'• <a href="{escape(w["url"], quote=True)}">{escape(str(w.get("title") or w["url"])[:60])}</a>'
                 for w in web[:8]]
    if watch_items:
        tail += ["", "👀 <b>Watchlist 언급</b> (음성 미포함)"]
        tail += [f'• {escape(w["headline"][:60])} <a href="{escape(w["link"], quote=True)}">원문</a>' for w in watch_items[:8]]
    if tail:
        msgs.append("\n".join(tail).strip())
    return msgs


def run_review(bot, state: dict, cfg: dict, now: datetime, usage: dict | None = None) -> str:
    """Daily Review 1회 생성·발송. 반환: 사용 엔진."""
    last = state.get("last_review_at")
    since = datetime.fromisoformat(last).astimezone(now.tzinfo) if last else now - timedelta(hours=24)
    items = collect(state, since, now)
    if not items:
        items = from_messages(state, cfg, since, now)   # 보고 기록이 아직 없을 때(기능 도입 직후) 수집 메시지로 대체
    if not items:
        bot.send(f"🎧 Daily Review · {_fmt(now)}\n{_fmt(since)} 이후 보고된 항목이 없어 생략합니다.")
        return "none"
    watch_items = [it for it in items if it.get("watch")]
    data, engine = write_script(items, since, now, cfg, usage)
    if not data:
        bot.send("⚠️ Daily Review 원고 생성에 실패했습니다(모든 엔진 실패). 다음 회차에 다시 시도합니다.")
        return "none"
    speech = to_speech(str(data["script"]))
    secs = 0.0
    with tempfile.TemporaryDirectory() as tmp:
        try:
            path, secs = make_audio(speech, cfg, Path(tmp))
            dur = f"{int(secs // 60)}분 {int(secs % 60)}초"
            bot.send_voice(path, caption=f"🎧 Daily Review · {now.month}/{now.day}({KDAY[now.weekday()]}) · {dur}")
        except Exception as e:  # noqa: BLE001
            log.warning("음성 생성·발송 실패: %s", e)
            bot.send(f"⚠️ 음성 생성에 실패해 대본만 보냅니다 ({type(e).__name__}).")
    for m in text_messages(data, items, since, now, engine, secs, watch_items):
        bot.send(m)
    return engine
