from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from digest import config as cfgmod
from digest import llm, report
from digest.analyze import classify, cluster
from digest.collector import ChannelUnavailable, fetch_channel, parse_page
from digest.commands import handle
from digest.main import due_daily, due_weekly, run
from digest.telegram import split_message

KST = ZoneInfo("Asia/Seoul")


def page(ch, items):
    """t.me/s 구조를 흉내 낸 HTML. items: [(id, iso_date, html_text)]"""
    blocks = []
    for mid, date, text in items:
        blocks.append(f'''
<div class="tgme_widget_message_wrap js-widget_message_wrap">
 <div class="tgme_widget_message text_not_supported_wrap js-widget_message" data-post="{ch}/{mid}">
  <div class="tgme_widget_message_bubble">
   <div class="tgme_widget_message_text js-message_text" dir="auto">{text}</div>
   <div class="tgme_widget_message_footer"><div class="tgme_widget_message_info">
    <a class="tgme_widget_message_date" href="https://t.me/{ch}/{mid}"><time datetime="{date}" class="time">10:00</time></a>
   </div></div>
  </div>
 </div>
</div>''')
    return f"<html><body><section class='tgme_channel_history'>{''.join(blocks)}</section></body></html>"


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat()


NOW = datetime(2026, 11, 12, 12, 10, tzinfo=KST)  # 목요일


class FakeBot:
    def __init__(self, updates=None):
        self.sent, self._updates, self.chat_id = [], updates or [], "42"

    def send(self, html, chat_id=None):
        self.sent.append(html)

    def updates(self, offset):
        return [u for u in self._updates if offset is None or u["update_id"] >= offset]

    def set_commands(self):
        pass


def upd(i, text, chat=42):
    return {"update_id": i, "message": {"chat": {"id": chat}, "text": text}}


# ---------- collector ----------
def test_parse_page_extracts_text_link_url():
    html = page("abc", [(10, "2026-11-12T01:00:00+00:00", '○○社 IPO 수요예측<br/>상단 확정 <a href="https://news.example.com/a">기사</a>')])
    [m] = parse_page(html, "abc")
    assert m.id == 10 and m.link == "https://t.me/abc/10"
    assert "상단 확정" in m.text and "\n" in m.text
    assert m.url == "https://news.example.com/a"


def test_fetch_paginates_until_last_id():
    t = iso(NOW)
    pages = {
        "https://t.me/s/abc": page("abc", [(i, t, f"msg {i}") for i in range(21, 41)]),
        "https://t.me/s/abc?before=21": page("abc", [(i, t, f"msg {i}") for i in range(1, 21)]),
    }
    msgs = fetch_channel("abc", last_id=15, fetch=lambda u: pages.get(u, "<html></html>"), sleep=0)
    assert [m.id for m in msgs] == list(range(16, 41))


def test_fetch_first_run_uses_lookback():
    now = datetime.now(timezone.utc)
    html = page("abc", [(1, iso(now - timedelta(hours=30)), "old"), (2, iso(now - timedelta(hours=1)), "new")])
    msgs = fetch_channel("abc", last_id=None, lookback_hours=12, fetch=lambda u: html, sleep=0)
    assert [m.id for m in msgs] == [2]


def test_unavailable_channel():
    with pytest.raises(ChannelUnavailable):
        fetch_channel("abc", None, fetch=lambda u: "<html></html>", sleep=0)


# ---------- analyze ----------
def M(key, text, date="2026-11-12T01:00:00+00:00", url=""):
    ch, mid = key.split("/")
    return {"key": key, "ch": ch, "id": int(mid), "text": text, "date": date, "link": f"https://t.me/{key}", "url": url}


def test_cluster_merges_near_duplicates_and_same_url():
    msgs = [
        M("a/1", "[속보] 삼성전자, 3분기 영업이익 10조원 기록… 시장 예상 상회"),
        M("b/7", "삼성전자 3분기 영업이익 10조원 기록, 시장 예상 상회 (속보)", date="2026-11-12T01:05:00+00:00"),
        M("c/3", "완전히 다른 기사 본문", url="https://x.com/1"),
        M("d/4", "제목만 다른 같은 기사", url="https://x.com/1"),
        M("e/5", "한국은행 기준금리 동결 결정"),
    ]
    cs = cluster(msgs)
    assert len(cs) == 3
    assert cs[0].channels == ["a", "b"]


def test_classify_tiers_exclude_watchlist():
    kw = {"urgent": ["공개매수"], "high": ["IPO", "CB"], "exclude": ["광고"]}
    wl = [{"name": "삼성바이오로직스", "alias": ["삼바"]}]
    cs = cluster([M("a/1", "△△ 공개매수 발표"), M("a/2", "○○ IPO 일정"), M("a/3", "광고 무료"),
                  M("a/4", "삼바 신규 수주"), M("a/5", "EBITDA 개선")])  # CB 단어경계: 'EBITDA'에 오탐 없어야
    kept, excl = classify(cs, kw, wl)
    assert [c.tier for c in kept][:2] == ["urgent", "high"]
    assert len(excl) == 1
    assert any(c.watch == ["삼성바이오로직스"] for c in kept)
    assert next(c for c in kept if "EBITDA" in c.head["text"]).tier == "normal"


# ---------- schedule ----------
def test_due_daily():
    sch = {"daily": ["08:00", "12:00", "18:00"], "weekdays_only": True}
    assert due_daily(NOW, sch, None) == NOW.replace(hour=12, minute=0)
    assert due_daily(NOW, sch, NOW.replace(hour=12, minute=5).isoformat()) is None
    assert due_daily(NOW.replace(hour=15), sch, None) is None            # 유예 2시간 초과
    sat = NOW + timedelta(days=2)
    assert due_daily(sat, sch, None) is None


def test_due_weekly():
    fri = datetime(2026, 11, 13, 19, 7, tzinfo=KST)
    assert due_weekly(fri, "FRI 19:00", None)
    assert not due_weekly(fri, "FRI 19:00", fri.isoformat())
    assert not due_weekly(fri, "off", None)
    assert not due_weekly(NOW, "FRI 19:00", None)


# ---------- config ----------
def test_config_validation_and_normalize():
    c = cfgmod.validate({"channels": ["@abcd_news", {"id": "https://t.me/s/efgh_news/12"}], "schedule": {"daily": ["8:00"]}})
    assert [x["id"] for x in c["channels"]] == ["abcd_news", "efgh_news"]
    assert c["schedule"]["daily"] == ["08:00"]
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.validate({"schedule": {"daily": ["25:00"]}})
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.validate({"schedule": {"weekly": "FRIDAY"}})


# ---------- commands ----------
def test_commands_modify_config():
    cfg = cfgmod.validate({})
    st = {"messages": [M("a/1", "○○社 매각 추진", date=iso(NOW))]}
    r, ch, _ = handle("/addch @good_chan, @bad_chan", cfg, st, NOW, channel_check=lambda c: c == "good_chan")
    assert ch and [c["id"] for c in cfg["channels"]] == ["good_chan"] and "bad_chan" in r
    handle("/urgent 공개매수, 블록딜", cfg, st, NOW)
    handle("/high 블록딜", cfg, st, NOW)          # 다른 단계로 이동
    assert "블록딜" in cfg["keywords"]["high"] and "블록딜" not in cfg["keywords"]["urgent"]
    handle("/watch 삼성바이오로직스 = 삼바, 207940", cfg, st, NOW)
    assert cfg["watchlist"] == [{"name": "삼성바이오로직스", "alias": ["삼바", "207940"]}]
    _, ch, _ = handle("/schedule 7:30 17:00", cfg, st, NOW)
    assert ch and cfg["schedule"]["daily"] == ["07:30", "17:00"]
    r, _, _ = handle("/search 매각", cfg, st, NOW)
    assert "1건" in r
    _, _, f = handle("/now", cfg, st, NOW)
    assert f == {"force_report": True}
    handle("/pause 2h", cfg, st, NOW)
    assert st["paused_until"]


# ---------- report / telegram ----------
def test_split_message():
    parts = split_message("\n".join(["x" * 100] * 100), limit=1000)
    assert all(len(p) <= 1000 for p in parts) and len(parts) > 5


def test_report_with_llm(monkeypatch):
    cs = cluster([M("a/1", "△△ 공개매수 발표"), M("b/2", "○○ IPO 수요예측 흥행"), M("c/3", "환율 1,400원 돌파")])
    kept, excl = classify(cs, {"urgent": ["공개매수"], "high": ["IPO"], "exclude": []}, [])

    def fake(items, max_items, cfg, usage=None):
        assert all("t" in i and "p" in i for i in items)
        return {"overview": "ECM 활발", "items": [{"ids": [1], "section": "딜·ECM", "headline": "○○ IPO 흥행", "importance": 3},
                                                  {"ids": [2], "section": "매크로·시장", "headline": "환율 1,400원", "importance": 1}]}, "gemini"
    monkeypatch.setattr(report, "summarize", fake)
    html, prov = report.build(kept, len(excl), 3, 10, {}, "뉴스 브리핑", NOW)
    assert prov == "gemini"
    assert "🔴" in html and "○○ IPO 흥행" in html and "⭐" in html and "https://t.me/b/2" in html


def test_llm_fallback_order(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    def boom(*a, **k): raise RuntimeError("429")
    monkeypatch.setattr(llm, "call_gemini", boom)
    monkeypatch.setattr(llm, "call_github", lambda *a, **k: '```json\n{"overview":"x","items":[]}\n```')
    usage = {}
    data, prov = llm.summarize([{"i": 0, "p": "normal", "ch": "a", "t": "hi"}], 5, {"gemini_model": "g", "github_model": "o"}, usage)
    assert prov == "github" and data["overview"] == "x" and usage == {"github": 1}


# ---------- end-to-end ----------
def test_run_end_to_end(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    root, sd = tmp_path, tmp_path / ".state"
    cfgmod.save(root / "config.yaml", cfgmod.validate({
        "channels": [{"id": "chan_a"}, {"id": "chan_b"}],
        "keywords": {"urgent": ["공개매수"], "high": ["IPO"], "exclude": ["광고"]},
        "watchlist": [{"name": "삼성바이오로직스", "alias": ["삼바"]}],
    }))
    t = iso(NOW - timedelta(minutes=20))
    pages = {
        "https://t.me/s/chan_a": page("chan_a", [(1, t, "△△ 공개매수 발표"), (2, t, "광고입니다"), (3, t, "삼바 신규 수주")]),
        "https://t.me/s/chan_b": page("chan_b", [(9, t, "△△ 공개매수 발표!"), (10, t, "○○ IPO 일정")]),
    }
    bot = FakeBot([upd(100, "/addch new_chan"), upd(101, "/settings", chat=999)])
    pages["https://t.me/s/new_chan"] = page("new_chan", [(5, t, "신규 채널 첫 메시지")])
    res = run(root, sd, now=NOW, bot=bot, fetch=lambda u: pages.get(u, "<html></html>"), channel_check=lambda c: True)

    assert res["config_changed"]
    assert "new_chan" in (root / "config.yaml").read_text()
    assert res["sent"].count("alert") == 2            # 공개매수(묶임) + 삼바
    assert "report" in res["sent"]                    # 12:00 슬롯
    report_html = bot.sent[-1]
    assert "요약 엔진 미사용" in report_html and "Watchlist" in report_html
    assert not any("현재 설정" in s for s in bot.sent)  # 타인 명령 무시
    assert (sd / "status.json").exists()

    # 같은 슬롯 재실행 → 재전송 없음, 새 메시지만 수집
    bot2 = FakeBot()
    res2 = run(root, sd, now=NOW + timedelta(minutes=30), bot=bot2, fetch=lambda u: pages.get(u, "<html></html>"))
    assert res2["sent"] == []


def test_bad_config_uses_last_good(tmp_path: Path):
    root, sd = tmp_path, tmp_path / ".state"
    cfgmod.save(root / "config.yaml", cfgmod.validate({}))
    run(root, sd, now=NOW.replace(hour=10), bot=FakeBot(), fetch=lambda u: "")
    (root / "config.yaml").write_text("channels: [\n  bad", encoding="utf-8")
    bot = FakeBot()
    run(root, sd, now=NOW.replace(hour=10, minute=40), bot=bot, fetch=lambda u: "")
    assert any("설정 파일 오류" in s for s in bot.sent)
    bot = FakeBot()
    run(root, sd, now=NOW.replace(hour=11), bot=bot, fetch=lambda u: "")
    assert not any("설정 파일 오류" in s for s in bot.sent)   # 같은 오류는 1회만 알림


def test_engine_order_and_skip_missing_keys(monkeypatch):
    calls = []
    monkeypatch.setattr(llm, "call_gemini", lambda *a, **k: calls.append("gemini") or (_ for _ in ()).throw(RuntimeError("429")))
    monkeypatch.setattr(llm, "call_claude", lambda *a, **k: calls.append("claude") or '{"overview":"c","items":[]}')
    monkeypatch.setattr(llm, "call_github", lambda *a, **k: calls.append("github") or '{"overview":"g","items":[]}')
    item = [{"i": 0, "p": "normal", "ch": "a", "t": "hi"}]
    monkeypatch.setenv("GEMINI_API_KEY", "k"); monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "c"); monkeypatch.setenv("GITHUB_TOKEN", "t")
    _, prov = llm.summarize(item, 5, {"order": ["gemini", "claude", "github"]})
    assert prov == "claude" and calls == ["gemini", "claude"]
    calls.clear()
    _, prov = llm.summarize(item, 5, {"order": ["github", "gemini"]})
    assert prov == "github" and calls == ["github"]
    calls.clear()
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")        # 키 없는 엔진은 건너뜀
    _, prov = llm.summarize(item, 5, {"order": ["claude"]})
    assert prov == "none" and calls == []
    assert cfgmod.validate({"llm": {"order": "Claude, gemini"}})["llm"]["order"] == ["claude", "gemini"]
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.validate({"llm": {"order": ["gpt"]}})


# ---------- 2차 개선 ----------
def test_link_preview_title_is_captured():
    html = '''<div class="tgme_widget_message" data-post="yd/5">
      <div class="tgme_widget_message_text"><a href="https://n.news.naver.com/a/1">https://n.news.naver.com/a/1</a></div>
      <a class="tgme_widget_message_link_preview" href="https://n.news.naver.com/a/1">
        <div class="link_preview_site_name">네이버 뉴스</div>
        <div class="link_preview_title">○○社, △△ 인수 추진</div>
        <div class="link_preview_description">본문 요약 문장</div></a>
      <a class="tgme_widget_message_date"><time datetime="2026-11-12T01:00:00+00:00"></time></a></div>'''
    [m] = parse_page(html, "yd")
    assert m.text.splitlines()[0] == "○○社, △△ 인수 추진 (네이버 뉴스)"
    assert "본문 요약 문장" in m.text and m.url == "https://n.news.naver.com/a/1"


def test_urgent_headline_only_and_channel_rules():
    kw = {"urgent": ["공개매수"], "high": ["의무공개매수"], "exclude": [], "urgent_headline_only": True}
    policy = M("a/1", "[연합] 자본시장 간담회 개최\n• 의무공개매수 개선은 소액주주 보호와…")
    deal = M("a/2", "[속보] △△, ○○ 공개매수 신고서 제출\n• 주당 3만원")
    k, _ = classify(cluster([policy, deal]), kw, [])
    tiers = {c.head["key"]: c.tier for c in k}
    assert tiers == {"a/1": "high", "a/2": "urgent"}
    from digest.analyze import headline
    assert headline("[현대차증권 반도체 윤동욱]\n에프엔에스테크 공개매수 결정\n본문") .endswith("공개매수 결정")
    kw["urgent_headline_only"] = False
    k, _ = classify(cluster([policy]), kw, [])
    assert k[0].tier == "urgent"
    # 채널별 제외·가중치
    chans = [{"id": "a", "exclude": ["[PR Newswire]"]}, {"id": "b", "weight": "low"}, {"id": "c", "weight": "high"}]
    msgs = [M("a/9", "[PR Newswire] 미국 소형주 배당 선언"), M("b/1", "B 채널 일반 기사 본문입니다 길게 작성"),
            M("c/1", "C 채널 일반 기사 본문입니다 다르게 작성"), M("b/2", "[PR Newswire] 다른 채널은 제외 안 됨 본문")]
    k, ex = classify(cluster(msgs), {"urgent": [], "high": [], "exclude": []}, [], chans)
    assert [c.head["key"] for c in ex] == ["a/9"]
    assert k[0].head["ch"] == "c" and k[-1].weight == "low"


def test_caption_merges_into_same_channel_report_only():
    long_ = M("cv/1", "[NH] 지엔씨에너지 3Q Review: 수주잔고 7,264억원 역대 최대, 매출 836억원 +20% 영업이익 75억원")
    cap = M("cv/2", "지엔씨에너지 수주잔고 추이", date="2026-11-12T01:10:00+00:00")
    cs = cluster([long_, cap])
    assert len(cs) == 1 and [m["key"] for m in cs[0].msgs] == ["cv/1", "cv/2"]
    other = M("zz/3", "지엔씨에너지 수주잔고 추이", date="2026-11-12T01:20:00+00:00")   # 다른 채널 캡션은 합치지 않음
    assert len(cluster([long_, other])) == 2


def test_post_json_retries_then_sse(monkeypatch):
    class R:
        def __init__(self, code, text, headers=None):
            self.status_code, self.text, self.headers = code, text, headers or {}
        def raise_for_status(self):
            if self.status_code >= 400: raise RuntimeError(self.status_code)
        def json(self):
            import json as j; return j.loads(self.text)
    seq = [R(503, ""), R(200, 'data: {"choices":[{"delta":{"content":"{\\"a\\":"}}]}\ndata: {"choices":[{"delta":{"content":"1}"}}]}\ndata: [DONE]')]
    monkeypatch.setattr(llm.requests, "post", lambda *a, **k: seq.pop(0))
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    d = llm._post_json("u", {}, {}, 5)
    assert d["choices"][0]["message"]["content"] == '{"a":1}'
    seq[:] = [R(200, "<html>oops</html>", {"content-type": "text/html"})]
    with pytest.raises(RuntimeError, match="JSON이 아닌 응답"):
        llm._post_json("u", {}, {}, 5)


def test_gemini_falls_back_to_second_model(monkeypatch):
    used = []
    def fake(url, headers, body, timeout, **k):
        used.append(url.split("/models/")[1].split(":")[0])
        if "lite" not in url: raise RuntimeError("503")
        return {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}
    monkeypatch.setattr(llm, "_post_json", fake)
    assert llm.call_gemini("s", "u", "gemini-flash-latest", "k", fallback_model="gemini-flash-lite-latest") == "ok"
    assert used == ["gemini-flash-latest", "gemini-flash-lite-latest"]


def test_newest_first_within_tier_and_period_header(monkeypatch):
    old = M("a/1", "오래된 일반 기사 본문 첫째", date="2026-11-14T08:00:00+00:00")
    new = M("a/2", "최신 일반 기사 본문 둘째 내용", date="2026-11-15T20:00:00+00:00")
    hi = M("a/3", "○○ 유상증자 결정 공시", date="2026-11-14T09:00:00+00:00")
    k, _ = classify(cluster([old, new, hi]), {"urgent": [], "high": ["유상증자"], "exclude": []}, [])
    assert [c.head["key"] for c in k] == ["a/3", "a/2", "a/1"]
    seen = {}
    def fake(items, n, cfg, usage=None):
        seen["ids"] = [i["i"] for i in items]
        return None, "none"
    monkeypatch.setattr(report, "summarize", fake)
    since = datetime(2026, 11, 14, 17, 10, tzinfo=KST)
    now = datetime(2026, 11, 16, 8, 44, tzinfo=KST)
    html, _ = report.build(k, 0, 3, 10, {}, "뉴스 브리핑", now, since=since)
    assert "🕒 11/14(토) 17:10 ~ 11/16(월) 08:44 · 수집 3건" in html
    assert seen["ids"] == [0, 1, 2]


# ---------- telegram 재시도 ----------
class _Resp:
    def __init__(self, status, data=None):
        self.status_code, self._data = status, data

    def json(self):
        if self._data is None:
            raise ValueError("not json")
        return self._data


def _fake_post(monkeypatch, responses):
    from digest import telegram
    calls = []
    def post(url, json=None, timeout=None):
        calls.append(url)
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(telegram.requests, "post", post)
    monkeypatch.setattr(telegram.time, "sleep", lambda s: None)
    return telegram.Bot("T", "1"), calls


def test_telegram_retries_bad_gateway(monkeypatch):
    import requests
    bot, calls = _fake_post(monkeypatch, [
        _Resp(502, {"ok": False, "description": "Bad Gateway"}),
        _Resp(502, None),                                  # HTML 응답
        requests.ConnectionError("x"),
        _Resp(200, {"ok": True, "result": {"message_id": 1}}),
    ])
    assert bot._call("sendMessage", text="hi") == {"message_id": 1}
    assert len(calls) == 4


def test_telegram_retries_network_error_then_gives_up(monkeypatch):
    import requests
    bot, calls = _fake_post(monkeypatch, [requests.ConnectionError("x")] * 4)
    with pytest.raises(RuntimeError, match="네트워크 오류"):
        bot._call("sendMessage", text="hi")
    assert len(calls) == 4


def test_telegram_client_error_fails_fast(monkeypatch):
    bot, calls = _fake_post(monkeypatch, [_Resp(400, {"ok": False, "description": "Bad Request: chat not found"})])
    with pytest.raises(RuntimeError, match="chat not found"):
        bot._call("sendMessage", text="hi")
    assert len(calls) == 1

# ---------- 음성 Daily Review ----------
from digest import review
from digest.main import due_review


def test_to_speech_normalizes_for_listening():
    t = review.to_speech("李대통령 \"美 금리\" HMM(011200.KS/매수) 3Q26 OP 1조원 YoY +370% ■ https://x.com/a 🚀 [3]")
    assert "이 대통령" in t and "미국" in t and "2026년 3분기" in t and "영업이익" in t and "전년 대비" in t
    assert "011200" not in t and "http" not in t and "🚀" not in t and "■" not in t and "[3]" not in t


def test_due_review_and_collect_window():
    sch = {"daily_review": "07:00", "weekdays_only": True}
    tue = datetime(2026, 11, 24, 7, 7, tzinfo=KST)
    assert due_review(tue, sch, None)
    assert not due_review(tue, sch, tue.replace(minute=5).isoformat())
    assert not due_review(tue.replace(hour=9), sch, None)          # 유예 1.5시간 초과
    assert not due_review(tue + timedelta(days=4), sch, None)        # 토요일
    assert not due_review(tue, {**sch, "daily_review": "off"}, None)
    it = lambda link, imp: {"section": "딜·ECM", "headline": link, "importance": imp, "tier": "high", "channels": ["a"],
                            "link": link, "url": "", "excerpt": "", "watch": False}
    state = {"report_log": [
        {"at": "2026-11-23T06:00:00+09:00", "kind": "report", "items": [it("old", 3)]},
        {"at": "2026-11-23T11:07:00+09:00", "kind": "report", "items": [it("a", 1), it("b", 3)]},
        {"at": "2026-11-23T17:07:00+09:00", "kind": "report", "items": [it("a", 1), it("c", 2)]},
        {"at": "2026-11-23T18:00:00+09:00", "kind": "weekly", "items": [it("w", 3)]}]}
    got = review.collect(state, datetime(2026, 11, 23, 7, 7, tzinfo=KST), tue)
    assert [x["link"] for x in got] == ["b", "c", "a"]


def test_run_review_sends_voice_and_split_script(monkeypatch, tmp_path):
    long_script = "\n\n".join(["가나다라마바사 " * 60] * 12)           # 약 5,800자 → 대본 메시지 여러 개
    monkeypatch.setattr(review, "write_script", lambda *a, **k: (
        {"script": long_script, "key_points": ["하나", "둘", "셋"], "refs": [1],
         "web_sources": [{"title": "뉴욕증시 마감", "url": "https://news.example/1"}]}, "claude"))
    audio = tmp_path / "r.ogg"; audio.write_bytes(b"x")
    monkeypatch.setattr(review, "make_audio", lambda text, cfg, d: (audio, 545.0))

    class B(FakeBot):
        def send_voice(self, path, caption=""):
            self.voice = (str(path), caption)
    bot = B()
    now = datetime(2026, 11, 24, 7, 7, tzinfo=KST)
    state = {"report_log": [{"at": "2026-11-23T17:07:00+09:00", "kind": "report", "items": [
        {"section": "M&A", "headline": "○○ 인수 추진", "importance": 3, "tier": "high", "channels": ["a"],
         "link": "https://t.me/a/1", "url": "", "excerpt": "본문", "watch": True}]}]}
    eng = review.run_review(bot, state, cfgmod.validate({}), now)
    assert eng == "claude" and "9분 5초" in bot.voice[1]
    blocks = [m for m in bot.sent if m.startswith("<blockquote expandable>")]
    assert len(blocks) >= 2 and all(len(m) < 4000 and m.endswith("</blockquote>") for m in blocks)
    assert "웹 검색 출처" in bot.sent[-1] and "Watchlist 언급" in bot.sent[-1]


def test_review_from_messages_when_no_log():
    now = datetime(2026, 11, 24, 7, 7, tzinfo=KST)
    state = {"messages": [M("a/1", "○○ 유상증자 결정", date="2026-11-23T08:00:00+00:00"),
                          M("a/2", "너무 오래된 기사", date="2026-11-20T08:00:00+00:00")]}
    items = review.from_messages(state, cfgmod.validate({"keywords": {"high": ["유상증자"]}}), now - timedelta(hours=24), now)
    assert [i["link"] for i in items] == ["https://t.me/a/1"] and items[0]["tier"] == "high"
