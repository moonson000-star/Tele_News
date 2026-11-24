"""1회 실행 진입점 (GitHub Actions가 30분마다 호출).

순서: 설정 로드 → 봇 명령 처리 → 채널 수집 → 즉시 알림 → (보고 시각이면) 요약 전송 → 상태 저장
"""
from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import config as cfgmod
from .analyze import classify, cluster
from .collector import ChannelUnavailable, channel_exists, fetch_channel
from .commands import handle
from .report import build, urgent_alert
from .review import run_review
from .telegram import Bot

KST = ZoneInfo("Asia/Seoul")
DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
KEEP_DAYS = 8
COMMANDS_VERSION = 2

log = logging.getLogger("digest")


def utc_iso(dt: datetime) -> str:
    """메시지 날짜는 UTC ISO 문자열로 저장되므로 비교도 UTC 문자열로."""
    return dt.astimezone(timezone.utc).isoformat()


# ---------- 상태 ----------
def load_state(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            log.warning("state.json 손상 — 새로 시작")
    return {}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=0), encoding="utf-8")


def write_status(path: Path, state: dict, cfg: dict, now: datetime) -> None:
    """대시보드용 경량 상태 파일."""
    status = {
        "updated_at": now.isoformat(),
        "last_report_at": state.get("last_report_at"),
        "last_weekly_at": state.get("last_weekly_at"),
        "paused_until": state.get("paused_until"),
        "config_error": state.get("config_error"),
        "channels": {c["id"]: state.get("channels", {}).get(c["id"], {}) for c in cfg["channels"]},
        "history": state.get("history", [])[-30:],
        "llm_usage": state.get("llm_usage", {}),
        "message_count_7d": sum(1 for m in state.get("messages", []) if m["date"] >= utc_iso(now - timedelta(days=7))),
    }
    path.write_text(json.dumps(status, ensure_ascii=False, indent=1), encoding="utf-8")


# ---------- 스케줄 ----------
def due_daily(now: datetime, sch: dict, last: str | None, grace_h: float = 2.0) -> datetime | None:
    """지금 보내야 할 정기 보고 슬롯(KST)이 있으면 반환."""
    if sch["weekdays_only"] and now.weekday() >= 5:
        return None
    last_dt = datetime.fromisoformat(last) if last else None
    for t in reversed(sch["daily"]):
        h, m = map(int, t.split(":"))
        slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if slot <= now < slot + timedelta(hours=grace_h):
            if last_dt is None or last_dt < slot:
                return slot
            return None
    return None


def due_review(now: datetime, sch: dict, last: str | None, grace_h: float = 1.5) -> bool:
    """음성 Daily Review 시각(평일만 설정 따름). 늦게 도착하면 출근길에 쓸모없으므로 유예 1.5시간."""
    t = sch.get("daily_review", "off")
    if t == "off" or (sch["weekdays_only"] and now.weekday() >= 5):
        return False
    h, m = map(int, t.split(":"))
    slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if not (slot <= now < slot + timedelta(hours=grace_h)):
        return False
    return last is None or datetime.fromisoformat(last) < slot


def due_weekly(now: datetime, weekly: str, last: str | None, grace_h: float = 6.0) -> bool:
    if weekly == "off":
        return False
    day, t = weekly.split()
    h, m = map(int, t.split(":"))
    slot = now.replace(hour=h, minute=m, second=0, microsecond=0) - timedelta(days=(now.weekday() - DAYS.index(day)) % 7)
    if not (slot <= now < slot + timedelta(hours=grace_h)):
        return False
    return last is None or datetime.fromisoformat(last) < slot


# ---------- 실행 ----------
def run(root: Path, state_dir: Path, now: datetime | None = None, bot: Bot | None = None,
        fetch=None, channel_check=None) -> dict:
    now = (now or datetime.now(timezone.utc)).astimezone(KST)
    cfg_path = root / "config.yaml"
    state_path = state_dir / "state.json"
    state = load_state(state_path)
    state.setdefault("channels", {})
    state.setdefault("messages", [])
    state.setdefault("history", [])
    state.setdefault("llm_usage", {})
    result = {"config_changed": False, "sent": []}

    bot = bot or Bot(os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"])

    # 1) 설정 로드 (오류 시 직전 정상 설정 사용 + 1회 알림)
    try:
        cfg = cfgmod.load(cfg_path)
        state["last_good_config"] = cfg
        state["config_error"] = None
    except cfgmod.ConfigError as e:
        cfg = cfgmod.validate(state.get("last_good_config") or {})
        if state.get("config_error") != str(e):
            bot.send(f"⚠️ <b>설정 파일 오류</b>: {e}\n직전 정상 설정으로 계속 동작합니다. config.yaml을 확인하세요.")
        state["config_error"] = str(e)

    if state.get("commands_version") != COMMANDS_VERSION:
        try:
            bot.set_commands()
            state["commands_version"] = COMMANDS_VERSION
        except Exception as e:  # noqa: BLE001
            log.warning("setMyCommands 실패: %s", e)

    # 2) 봇 명령 처리 (소유자 chat_id만)
    flags: dict = {}
    try:
        ups = bot.updates(state.get("tg_offset"))
    except Exception as e:  # noqa: BLE001
        log.warning("getUpdates 실패: %s", e)
        ups = []
    # 3) 먼저 수집해야 /search가 최신 데이터를 봄 → 명령은 수집 후 처리
    pending_cmds = []
    for u in ups:
        state["tg_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != bot.chat_id:
            continue  # 소유자 외 무시
        if msg.get("text"):
            pending_cmds.append(msg["text"])

    # 3) 채널 수집
    known = {m["key"] for m in state["messages"]}
    new_msgs: list[dict] = []
    for ch in [c["id"] for c in cfg["channels"] if c["enabled"]]:
        st = state["channels"].setdefault(ch, {})
        try:
            msgs = fetch_channel(ch, st.get("last_id"), cfg["summary"]["first_run_lookback_hours"], fetch=fetch,
                                 sleep=0 if fetch else 1.0, now=now)
            st.update(error=None, last_ok=now.isoformat())
            for m in msgs:
                d = m.to_dict()
                d["text"] = d["text"][:2000]
                if d["key"] not in known:
                    new_msgs.append(d)
                    known.add(d["key"])
                st["last_id"] = max(st.get("last_id") or 0, m.id)
            st["collected_total"] = st.get("collected_total", 0) + len(msgs)
        except ChannelUnavailable:
            st["error"] = "웹 미리보기 없음(비공개·미리보기 차단·채널명 오류)"
        except Exception as e:  # noqa: BLE001
            st["error"] = f"수집 실패: {type(e).__name__}"
            log.warning("%s 수집 실패: %s", ch, e)
    for d in new_msgs:
        d["reported"] = False
        d["alerted"] = False
    state["messages"].extend(new_msgs)
    cutoff = utc_iso(now - timedelta(days=KEEP_DAYS))
    state["messages"] = [m for m in state["messages"] if m["date"] >= cutoff]

    # 4) 명령 실행
    for text in pending_cmds:
        reply, changed, f = handle(text, cfg, state, now, channel_check=channel_check or (lambda c: channel_exists(c)))
        flags.update(f)
        if changed:
            result["config_changed"] = True
            cfg = cfgmod.validate(cfg)
        bot.send(reply)
    if result["config_changed"]:
        cfgmod.save(cfg_path, cfg)
        state["last_good_config"] = cfg

    paused = bool(state.get("paused_until")) and datetime.fromisoformat(state["paused_until"]) > now
    if state.get("paused_until") and not paused:
        state["paused_until"] = None

    today = now.strftime("%Y-%m-%d")
    usage = state["llm_usage"].setdefault(today, {})
    state["llm_usage"] = {k: v for k, v in state["llm_usage"].items() if k >= (now - timedelta(days=35)).strftime("%Y-%m-%d")}

    # 5) 즉시 알림 (긴급 키워드·Watchlist, LLM 미사용)
    if cfg["schedule"]["urgent_alert"] and not paused:
        fresh = [m for m in state["messages"] if not m.get("alerted")]
        if fresh:
            kept, _ = classify(cluster(fresh), cfg["keywords"], cfg["watchlist"], cfg["channels"])
            recent = utc_iso(now - timedelta(hours=3))   # 첫 수집 시 과거 메시지 알림 폭주 방지
            for c in kept:
                if (c.tier == "urgent" or c.watch) and c.head["date"] >= recent:
                    bot.send(urgent_alert(c))
                    result["sent"].append("alert")
            for m in fresh:
                m["alerted"] = True

    # 6) 정기 보고
    slot = None if paused else due_daily(now, cfg["schedule"], state.get("last_report_at"))
    if flags.get("force_report") or slot:
        pending = [m for m in state["messages"] if not m.get("reported")]
        if pending or cfg["schedule"]["send_empty"] or flags.get("force_report"):
            kept, excl = classify(cluster(pending), cfg["keywords"], cfg["watchlist"], cfg["channels"])
            title = "즉시 요약" if flags.get("force_report") and not slot else "뉴스 브리핑"
            if pending:
                prev = state.get("last_report_at")
                since = (datetime.fromisoformat(prev) if prev
                         else datetime.fromisoformat(min(m["date"] for m in pending))).astimezone(KST)
                logged: list = []
                html, provider = build(kept, len(excl), len(pending), cfg["summary"]["max_items"], cfg["llm"], title, now,
                                       since=since, usage=usage, log=logged)
                state.setdefault("report_log", []).append({"at": now.isoformat(), "kind": "report", "items": logged})
            else:
                html, provider = f"📊 <b>{title}</b> · 지난 보고 이후 새 메시지 없음", "none"
            bot.send(html)
            result["sent"].append("report")
            state["history"].append({"at": now.isoformat(), "kind": "report", "raw": len(pending),
                                     "clusters": len(kept), "excluded": len(excl), "engine": provider})
            for m in pending:
                m["reported"] = True
        state["last_report_at"] = now.isoformat()

    # 7) 주간 다이제스트
    if flags.get("force_weekly") or (not paused and due_weekly(now, cfg["schedule"]["weekly"], state.get("last_weekly_at"))):
        since = utc_iso(now - timedelta(days=7))
        week = [m for m in state["messages"] if m["date"] >= since]
        kept, excl = classify(cluster(week), cfg["keywords"], cfg["watchlist"], cfg["channels"])
        if week:
            html, provider = build(kept, len(excl), len(week), max(15, cfg["summary"]["max_items"] * 2),
                                   cfg["llm"], "주간 다이제스트", now, since=now - timedelta(days=7), usage=usage)
        else:
            html, provider = "📅 <b>주간 다이제스트</b> · 최근 7일 수집 메시지 없음", "none"
        bot.send(html)
        result["sent"].append("weekly")
        state["history"].append({"at": now.isoformat(), "kind": "weekly", "raw": len(week),
                                 "clusters": len(kept), "excluded": len(excl), "engine": provider})
        state["last_weekly_at"] = now.isoformat()

    # 8) 음성 Daily Review
    review_due = (not paused) and due_review(now, cfg["schedule"], state.get("last_review_at"))
    if flags.get("force_review") or review_due:
        engine = run_review(bot, state, cfg, now, usage)
        result["sent"].append("review")
        state["history"].append({"at": now.isoformat(), "kind": "review", "raw": 0, "clusters": 0, "excluded": 0,
                                 "engine": engine})
        state["last_review_at"] = now.isoformat()

    keep = (now - timedelta(days=KEEP_DAYS)).isoformat()
    state["report_log"] = [r for r in state.get("report_log", []) if r["at"] >= keep]
    state["history"] = state["history"][-100:]
    state["last_run_at"] = now.isoformat()
    save_state(state_path, state)
    write_status(state_dir / "status.json", state, cfg, now)
    return result


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    root = Path(os.environ.get("DIGEST_ROOT", "."))
    state_dir = Path(os.environ.get("DIGEST_STATE_DIR", ".state"))
    for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        if not os.environ.get(k):
            log.error("환경변수 %s 가 없습니다 (GitHub Secrets 확인)", k)
            return 1
    res = run(root, state_dir)
    log.info("완료: 설정변경=%s, 전송=%s", res["config_changed"], res["sent"])
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"config_changed={'true' if res['config_changed'] else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
