"""LLM 요약. 엔진 순서는 config.yaml의 llm.order로 지정 (기본: gemini → claude → github).

- gemini: Gemini API 무료 등급 (GEMINI_API_KEY)
- claude: Claude 구독 — Claude Code CLI 비대화형 실행 (CLAUDE_CODE_OAUTH_TOKEN, `claude setup-token`으로 발급)
- github: GitHub Models 무료 등급 (Actions 내장 GITHUB_TOKEN)
모두 실패하면 None → 호출 측이 키워드 우선순위 목록으로 대체.

Watchlist·설정값은 프롬프트에 넣지 않는다. 공개 채널 메시지 본문만 전송.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time

import requests

log = logging.getLogger(__name__)

SECTIONS = ["딜·ECM", "M&A", "자본시장·규제", "매크로·시장", "산업·기업", "기타"]

SYSTEM = (
    "너는 한국 투자은행(IB) 뱅커를 위한 뉴스 브리핑 담당자다. "
    "입력은 텔레그램 뉴스 채널 메시지 목록이며, 각 항목에는 번호(i)와 우선순위(p: urgent/high/normal)가 있다. "
    "할 일: (1) 같은 사건을 다룬 항목은 하나로 묶는다. (2) IB 업무(IPO·ECM·DCM·M&A·인수금융·지배구조·규제) 관점에서 중요도 순으로 고른다. "
    "p가 urgent/high인 항목을 우선 고려하고, w(채널 가중치)가 high면 중요도를 높이고 low면 낮춘다. (3) 각 항목을 한국어 한 문장(60자 이내)으로 요약한다. 숫자·기업명은 원문 그대로 쓰고 추측하지 않는다. "
    "출력은 JSON 하나만: "
    '{"overview": "전체 흐름 1~2문장", "items": [{"ids": [번호...], "section": "섹션", "headline": "요약", "importance": 1~3}]} '
    f"section은 다음 중 하나: {', '.join(SECTIONS)}. importance 3이 가장 중요."
)


def build_user_prompt(items: list[dict], max_items: int) -> str:
    lines = [f"아래 {len(items)}개 항목 중 중요한 것 최대 {max_items}개를 골라 요약하라.", ""]
    for it in items:
        lines.append(json.dumps(it, ensure_ascii=False))
    return "\n".join(lines)


def parse_json(text: str) -> dict | None:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                return None
    return None


RETRY_STATUS = {429, 500, 502, 503, 504}


def _post_json(url: str, headers: dict, body: dict, timeout: int, retries: int = 2, backoff=(5, 15)) -> dict:
    """POST 후 JSON 응답 반환. 일시 오류(429·5xx)는 잠시 후 재시도. 응답이 JSON이 아니면 진단 정보를 담아 예외."""
    for attempt in range(retries + 1):
        r = requests.post(url, headers={"Content-Type": "application/json", **headers}, json=body, timeout=timeout)
        if r.status_code in RETRY_STATUS and attempt < retries:
            wait = backoff[min(attempt, len(backoff) - 1)]
            try:
                wait = min(30, max(wait, int(r.headers.get("Retry-After", 0))))
            except ValueError:
                pass
            log.info("일시 오류 %s — %s초 후 재시도 (%s/%s)", r.status_code, wait, attempt + 1, retries)
            time.sleep(wait)
            continue
        r.raise_for_status()
        try:
            return r.json()
        except ValueError:
            text = r.text
            # 스트리밍(SSE) 형식으로 온 경우: 마지막 data 줄들을 이어 붙여 처리
            if "data:" in text:
                chunks = []
                for line in text.splitlines():
                    line = line.strip()
                    if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]"):
                        try:
                            d = json.loads(line[5:])
                            chunks.append(d["choices"][0].get("delta", {}).get("content") or "")
                        except (ValueError, KeyError, IndexError):
                            pass
                if chunks:
                    return {"choices": [{"message": {"content": "".join(chunks)}}]}
            raise RuntimeError(f"JSON이 아닌 응답: HTTP {r.status_code}, content-type={r.headers.get('content-type')}, "
                               f"본문 앞부분={text[:150]!r}") from None
    raise RuntimeError("재시도 초과")


def call_gemini(system: str, user: str, model: str, api_key: str, timeout: int = 90,
                fallback_model: str | None = None) -> str:
    """Gemini 호출. 혼잡(503 등)이 계속되면 보조 모델(fallback_model)로 한 번 더 시도."""
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
    }
    models = [model] + ([fallback_model] if fallback_model and fallback_model != model else [])
    last: Exception | None = None
    for mdl in models:
        try:
            data = _post_json(f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent",
                              {"x-goog-api-key": api_key}, body, timeout)
            return data["candidates"][0]["content"]["parts"][0]["text"]
        except Exception as e:  # noqa: BLE001
            last = e
            log.warning("Gemini %s 실패: %s", mdl, _redact(str(e)))
    raise RuntimeError(f"Gemini 모든 모델 실패: {_redact(str(last))}")


def call_github(system: str, user: str, model: str, token: str, timeout: int = 90) -> str:
    data = _post_json(
        "https://models.github.ai/inference/chat/completions",
        {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
        {"model": model, "temperature": 0.2, "stream": False,
         "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]},
        timeout,
    )
    return data["choices"][0]["message"]["content"]


def _claude_bin() -> str:
    """claude CLI 경로. 없으면 이 시점에만 설치(실행 시간 절약을 위해 필요할 때만)."""
    path = shutil.which("claude")
    if path:
        return path
    log.info("Claude Code CLI 설치 중…")
    subprocess.run(["npm", "install", "-g", "--silent", "@anthropic-ai/claude-code"], check=True,
                   stdout=subprocess.DEVNULL, timeout=240)
    path = shutil.which("claude")
    if not path:
        raise RuntimeError("claude CLI 설치 실패")
    return path


def call_claude(system: str, user: str, model: str, timeout: int = 240, tools: str = "") -> str:
    """Claude 구독으로 1회 호출. 기본은 도구를 모두 끈 상태(tools="")로, 빈 임시 폴더에서 실행.

    tools="WebSearch"처럼 지정하면 그 도구만 허용(파일·명령 실행 도구는 계속 차단)."""
    cmd = [_claude_bin(), "-p", "--model", model, "--output-format", "json", "--tools", tools,
           "--system-prompt", system, "--no-session-persistence", "--strict-mcp-config"]
    if tools:
        cmd += ["--allowedTools", tools]
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "GITHUB_TOKEN", "GEMINI_API_KEY",
                                                           "TELEGRAM_BOT_TOKEN")}
    with tempfile.TemporaryDirectory() as tmp:
        r = subprocess.run(cmd, input=user, capture_output=True, text=True, timeout=timeout, cwd=tmp, env=env)
    try:
        data = json.loads(r.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude 실행 실패(exit {r.returncode}): {r.stderr[-300:]}") from None
    if data.get("is_error") or r.returncode != 0:
        raise RuntimeError(f"claude 오류: {str(data.get('result', ''))[:300]}")
    return data["result"]


ENGINES = ("gemini", "claude", "github")

# 공급자별 1회 요청에 넣을 본문 글자 수 상한(대략). GitHub Models 무료 등급은 요청당 토큰 한도가 작음.
BUDGET = {"gemini": 60000, "claude": 60000, "github": 5000}
PER_ITEM = {"gemini": 400, "claude": 400, "github": 180}


def _chunks(items: list[dict], provider: str) -> list[list[dict]]:
    out, cur, size = [], [], 0
    for it in items:
        it = dict(it, t=it["t"][: PER_ITEM[provider]])
        n = len(it["t"]) + 40
        if cur and size + n > BUDGET[provider]:
            out.append(cur)
            cur, size = [], 0
        cur.append(it)
        size += n
    if cur:
        out.append(cur)
    return out


def summarize(items: list[dict], max_items: int, llm_cfg: dict, usage: dict | None = None) -> tuple[dict | None, str]:
    """items: [{"i": int, "p": tier, "ch": str, "t": text}] → ({overview, items}, provider)."""
    available = {
        "gemini": (os.environ.get("GEMINI_API_KEY"),
                   lambda s, u: call_gemini(s, u, llm_cfg.get("gemini_model", "gemini-flash-latest"), os.environ["GEMINI_API_KEY"],
                                           fallback_model=llm_cfg.get("gemini_fallback_model"))),
        "claude": (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"),
                   lambda s, u: call_claude(s, u, llm_cfg.get("claude_model", "sonnet"))),
        "github": (os.environ.get("GITHUB_TOKEN"),
                   lambda s, u: call_github(s, u, llm_cfg.get("github_model", "openai/gpt-4.1-mini"), os.environ["GITHUB_TOKEN"])),
    }
    order = llm_cfg.get("order") or list(ENGINES)
    providers = [(n, available[n][1]) for n in order if n in available and available[n][0]]
    if not items:
        return {"overview": "", "items": []}, "none"

    for name, fn in providers:
        try:
            chunks = _chunks(items, name)
            if len(chunks) > 10:
                chunks = chunks[:10]   # 과도한 호출 방지(우선순위순 정렬되어 있으므로 상위만)
            merged = {"overview": "", "items": []}
            for ch in chunks:
                per = max_items if len(chunks) == 1 else max(3, max_items // len(chunks) + 2)
                raw = fn(SYSTEM, build_user_prompt(ch, per))
                if usage is not None:
                    usage[name] = usage.get(name, 0) + 1
                data = parse_json(raw)
                if not data or not isinstance(data.get("items"), list):
                    raise ValueError("JSON 파싱 실패")
                merged["overview"] = merged["overview"] or str(data.get("overview", ""))
                merged["items"].extend(data["items"])
            return merged, name
        except Exception as e:  # noqa: BLE001 — 다음 공급자로 넘어감
            log.warning("LLM %s 실패: %s", name, _redact(str(e)))
    return None, "none"


def _redact(s: str) -> str:
    return re.sub(r"(key=|Bearer )[\w\-\.]+", r"\1***", s)
