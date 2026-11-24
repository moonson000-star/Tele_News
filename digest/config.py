"""config.yaml 로드·검증·저장."""
from __future__ import annotations

import copy
import re
from pathlib import Path

import yaml

DEFAULTS: dict = {
    "channels": [],
    "keywords": {"urgent": [], "high": [], "exclude": [], "urgent_headline_only": True},
    "watchlist": [],
    "schedule": {
        "daily": ["08:00", "12:00", "18:00"],
        "weekdays_only": True,
        "weekly": "FRI 19:00",
        "urgent_alert": True,
        "send_empty": False,
        "daily_review": "07:00",
    },
    "review": {
        "engine_order": ["claude", "gemini", "github"],
        "claude_model": "sonnet",
        "web_search": True,
        "voice": "ko-KR-SunHiNeural",
        "rate": "+5%",
        "max_minutes": 10,
    },
    "summary": {"max_items": 10, "first_run_lookback_hours": 12},
    "llm": {
        "order": ["gemini", "claude", "github"],
        "gemini_model": "gemini-flash-latest",
        "gemini_fallback_model": "gemini-flash-lite-latest",
        "claude_model": "sonnet",
        "github_model": "openai/gpt-4.1-mini",
    },
    "dashboard_url": "",
}

TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
CHANNEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")


ENGINES = ("gemini", "claude", "github")


class ConfigError(ValueError):
    pass


def normalize_channel(raw: str) -> str:
    """'@abc', 't.me/abc', 'https://t.me/s/abc/123' → 'abc'"""
    s = raw.strip()
    s = re.sub(r"^https?://", "", s)
    s = re.sub(r"^(www\.)?t(elegram)?\.me/", "", s)
    s = re.sub(r"^s/", "", s)
    s = s.lstrip("@").split("/")[0].split("?")[0]
    return s


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _str_list(v, field: str) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        v = [x for x in re.split(r"[,\n]", v)]
    if not isinstance(v, list):
        raise ConfigError(f"{field}: 목록 형식이어야 합니다")
    return [str(x).strip() for x in v if str(x).strip()]


def validate(cfg: dict) -> dict:
    """형식 검증 + 정규화. 문제 있으면 ConfigError."""
    if not isinstance(cfg, dict):
        raise ConfigError("최상위가 key: value 형식이 아닙니다")
    cfg = _merge(DEFAULTS, cfg)

    chans = []
    seen = set()
    for i, c in enumerate(cfg.get("channels") or []):
        if isinstance(c, str):
            c = {"id": c, "enabled": True}
        if not isinstance(c, dict) or "id" not in c:
            raise ConfigError(f"channels[{i}]: id가 없습니다")
        cid = normalize_channel(str(c["id"]))
        if not CHANNEL_RE.match(cid):
            raise ConfigError(f"channels[{i}]: 채널 아이디 형식 오류 ({c['id']})")
        if cid.lower() in seen:
            continue
        seen.add(cid.lower())
        ch = {"id": cid, "enabled": bool(c.get("enabled", True))}
        weight = str(c.get("weight") or "normal").lower()
        if weight not in ("high", "normal", "low"):
            raise ConfigError(f"channels[{i}].weight: high / normal / low 중 하나여야 합니다 ({weight})")
        if weight != "normal":
            ch["weight"] = weight
        ex = _str_list(c.get("exclude"), f"channels[{i}].exclude")
        if ex:
            ch["exclude"] = ex
        chans.append(ch)
    cfg["channels"] = chans

    kw = cfg["keywords"]
    for tier in ("urgent", "high", "exclude"):
        kw[tier] = _str_list(kw.get(tier), f"keywords.{tier}")
    kw["urgent_headline_only"] = bool(kw.get("urgent_headline_only", True))

    wl = []
    for i, w in enumerate(cfg.get("watchlist") or []):
        if isinstance(w, str):
            w = {"name": w}
        if not isinstance(w, dict) or not str(w.get("name", "")).strip():
            raise ConfigError(f"watchlist[{i}]: name이 없습니다")
        wl.append({"name": str(w["name"]).strip(), "alias": _str_list(w.get("alias"), f"watchlist[{i}].alias")})
    cfg["watchlist"] = wl

    sch = cfg["schedule"]
    sch["daily"] = _str_list(sch.get("daily"), "schedule.daily")
    for t in sch["daily"]:
        if not TIME_RE.match(t):
            raise ConfigError(f"schedule.daily: 시각 형식 오류 ({t}) — 예: 08:00")
    sch["daily"] = sorted({f"{int(t.split(':')[0]):02d}:{t.split(':')[1]}" for t in sch["daily"]})
    weekly = str(sch.get("weekly") or "off").strip().upper()
    if weekly not in ("OFF", ""):
        parts = weekly.split()
        if len(parts) != 2 or parts[0] not in DAYS or not TIME_RE.match(parts[1]):
            raise ConfigError(f"schedule.weekly: 형식 오류 ({weekly}) — 예: FRI 19:00 또는 off")
        sch["weekly"] = weekly
    else:
        sch["weekly"] = "off"
    dr = str(sch.get("daily_review") or "off").strip()
    if dr.lower() in ("off", ""):
        sch["daily_review"] = "off"
    elif TIME_RE.match(dr):
        sch["daily_review"] = f"{int(dr.split(':')[0]):02d}:{dr.split(':')[1]}"
    else:
        raise ConfigError(f"schedule.daily_review: 시각 형식 오류 ({dr}) — 예: 07:00 또는 off")
    rv = cfg["review"]
    rv["engine_order"] = [e for e in (x.lower() for x in _str_list(rv.get("engine_order"), "review.engine_order")) if e in ENGINES]
    rv["web_search"] = bool(rv.get("web_search", True))
    if not re.fullmatch(r"[+-]?\d{1,2}%", str(rv.get("rate", "+5%"))):
        raise ConfigError(f"review.rate: 형식 오류 ({rv.get('rate')}) — 예: +5%")
    try:
        rv["max_minutes"] = max(3, min(20, int(rv.get("max_minutes", 10))))
    except (TypeError, ValueError) as e:
        raise ConfigError(f"review.max_minutes: 숫자 형식 오류 ({e})")
    for b in ("weekdays_only", "urgent_alert", "send_empty"):
        sch[b] = bool(sch.get(b))

    sm = cfg["summary"]
    try:
        sm["max_items"] = max(1, min(50, int(sm.get("max_items", 10))))
        sm["first_run_lookback_hours"] = max(1, min(72, int(sm.get("first_run_lookback_hours", 12))))
    except (TypeError, ValueError) as e:
        raise ConfigError(f"summary: 숫자 형식 오류 ({e})")
    llm = cfg["llm"]
    order = []
    for e in _str_list(llm.get("order"), "llm.order"):
        e = e.lower()
        if e not in ENGINES:
            raise ConfigError(f"llm.order: 알 수 없는 엔진 ({e}) — gemini, claude, github 중 선택")
        if e not in order:
            order.append(e)
    llm["order"] = order   # 빈 목록이면 LLM 없이 키워드 목록만 전송
    cfg["dashboard_url"] = str(cfg.get("dashboard_url") or "")
    return cfg


def load(path: Path) -> dict:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        mark = getattr(e, "problem_mark", None)
        where = f" ({mark.line + 1}번째 줄)" if mark else ""
        raise ConfigError(f"YAML 문법 오류{where}") from e
    return validate(raw)


def dump(cfg: dict) -> str:
    return yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False, default_flow_style=None, width=4096)


def save(path: Path, cfg: dict) -> None:
    path.write_text(dump(cfg), encoding="utf-8")
