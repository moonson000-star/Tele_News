"""봇 명령어 처리. 설정 변경은 cfg(dict)를 직접 수정하고 변경 여부를 반환."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from html import escape

from .analyze import first_line
from .config import TIME_RE, CHANNEL_RE, normalize_channel
from .telegram import COMMANDS


def _items(arg: str) -> list[str]:
    return [x.strip() for x in re.split(r"[,\n]", arg) if x.strip()]


def settings_text(cfg: dict, state: dict) -> str:
    ch = cfg["channels"]
    kw = cfg["keywords"]
    sch = cfg["schedule"]
    lines = ["⚙️ <b>현재 설정</b>", "", f"📡 <b>채널</b> ({sum(c['enabled'] for c in ch)}/{len(ch)} 사용)"]
    for c in ch:
        err = state.get("channels", {}).get(c["id"], {}).get("error")
        extra = {"high": " ↑가중치", "low": " ↓가중치"}.get(c.get("weight", "normal"), "")
        if c.get("exclude"):
            extra += f" · 제외 {escape(', '.join(c['exclude']))}"
        lines.append(f"{'✅' if c['enabled'] else '⏸'} @{escape(c['id'])}{extra}" + (f" ⚠️ {escape(err)}" if err else ""))
    lines += ["", "🔑 <b>키워드</b>",
              f"🔴 긴급{' (제목만)' if kw.get('urgent_headline_only', True) else ''}: {escape(', '.join(kw['urgent']) or '-')}",
              f"🟡 중요: {escape(', '.join(kw['high']) or '-')}",
              f"⚪ 제외: {escape(', '.join(kw['exclude']) or '-')}",
              "", "👀 <b>Watchlist</b>"]
    for w in cfg["watchlist"]:
        lines.append(f"• {escape(w['name'])}" + (f" ({escape(', '.join(w['alias']))})" if w["alias"] else ""))
    if not cfg["watchlist"]:
        lines.append("-")
    lines += ["", "⏰ <b>보고 주기</b>",
              f"정기: {', '.join(sch['daily']) or '없음'} ({'평일만' if sch['weekdays_only'] else '매일'})",
              f"주간: {sch['weekly']} · 긴급 즉시알림: {'켜짐' if sch['urgent_alert'] else '꺼짐'}",
              f"🎧 음성 Daily Review: {sch.get('daily_review', 'off')}"]
    pu = state.get("paused_until")
    if pu:
        lines.append(f"⏸ 일시정지: {pu[:16].replace('T', ' ')}까지")
    return "\n".join(lines)


def menu_text(cfg: dict) -> str:
    lines = ["🤖 <b>명령어</b> (다음 실행 때 처리, 최대 약 30분)", ""]
    lines += [f"/{c} — {escape(d)}" for c, d in COMMANDS]
    if cfg.get("dashboard_url"):
        lines += ["", f'🖥 <a href="{escape(cfg["dashboard_url"], quote=True)}">웹 대시보드 열기</a>']
    return "\n".join(lines)


def handle(text: str, cfg: dict, state: dict, now: datetime, channel_check=None) -> tuple[str, bool, dict]:
    """명령 1건 처리 → (답장 HTML, 설정 변경 여부, 실행 플래그)."""
    m = re.match(r"^/(\w+)(?:@\w+)?\s*(.*)$", text.strip(), re.S)
    if not m:
        return "명령어는 /로 시작합니다. /menu 를 보내보세요.", False, {}
    cmd, arg = m.group(1).lower(), m.group(2).strip()
    kw = cfg["keywords"]

    if cmd in ("menu", "help", "start"):
        return menu_text(cfg), False, {}
    if cmd == "settings":
        return settings_text(cfg, state), False, {}
    if cmd == "now":
        return "⏳ 이번 실행에서 즉시 요약을 보냅니다.", False, {"force_report": True}
    if cmd == "weekly":
        return "⏳ 이번 실행에서 주간 다이제스트를 보냅니다.", False, {"force_weekly": True}
    if cmd == "review":
        return "🎧 이번 실행에서 음성 Daily Review를 만듭니다(2~5분 소요).", False, {"force_review": True}

    if cmd == "search":
        if not arg:
            return "사용법: /search 기업명", False, {}
        q = arg.lower()
        since = (now - timedelta(days=7)).astimezone(timezone.utc).isoformat()
        hits = [m for m in state.get("messages", []) if m["date"] >= since and q in m["text"].lower()]
        hits.sort(key=lambda m: m["date"], reverse=True)
        if not hits:
            return f"🔍 최근 7일간 '{escape(arg)}' 언급 없음", False, {}
        lines = [f"🔍 <b>'{escape(arg)}'</b> 최근 7일 {len(hits)}건 (최신 15건)"]
        for h in hits[:15]:
            lines.append(f"• {h['date'][5:10]} {escape(first_line(h['text'], 70))} [{escape(h['ch'])}] "
                         f'<a href="{escape(h["link"], quote=True)}">원문</a>')
        return "\n".join(lines), False, {}

    if cmd == "addch":
        added, bad = [], []
        for raw in _items(arg.replace(" ", ",")):
            cid = normalize_channel(raw)
            if not CHANNEL_RE.match(cid):
                bad.append(f"{raw}(형식 오류)")
                continue
            if any(c["id"].lower() == cid.lower() for c in cfg["channels"]):
                for c in cfg["channels"]:
                    if c["id"].lower() == cid.lower():
                        c["enabled"] = True
                added.append(cid)
                continue
            if channel_check and not channel_check(cid):
                bad.append(f"{cid}(웹 미리보기 불가)")
                continue
            cfg["channels"].append({"id": cid, "enabled": True})
            added.append(cid)
        msg = []
        if added:
            msg.append("✅ 채널 추가: " + ", ".join("@" + escape(a) for a in added))
        if bad:
            msg.append("❌ 추가 실패: " + escape(", ".join(bad)))
        return "\n".join(msg) or "사용법: /addch @채널아이디", bool(added), {}

    if cmd == "delch":
        ids = {normalize_channel(x).lower() for x in _items(arg.replace(" ", ","))}
        before = len(cfg["channels"])
        cfg["channels"] = [c for c in cfg["channels"] if c["id"].lower() not in ids]
        n = before - len(cfg["channels"])
        return (f"🗑 채널 {n}개 삭제" if n else "해당 채널이 없습니다"), bool(n), {}

    if cmd in ("urgent", "high", "exclude"):
        words = _items(arg)
        if not words:
            return f"사용법: /{cmd} 단어1, 단어2", False, {}
        for w in words:
            for tier in ("urgent", "high", "exclude"):
                kw[tier] = [x for x in kw[tier] if x.lower() != w.lower()]
            kw[cmd].append(w)
        label = {"urgent": "🔴 긴급", "high": "🟡 중요", "exclude": "⚪ 제외"}[cmd]
        return f"{label} 키워드에 추가: {escape(', '.join(words))}", True, {}

    if cmd == "kwdel":
        words = {w.lower() for w in _items(arg)}
        n = 0
        for tier in ("urgent", "high", "exclude"):
            before = len(kw[tier])
            kw[tier] = [x for x in kw[tier] if x.lower() not in words]
            n += before - len(kw[tier])
        return (f"키워드 {n}개 삭제" if n else "해당 키워드가 없습니다"), bool(n), {}

    if cmd == "watch":
        if not arg:
            return "사용법: /watch 회사명 = 별칭1, 별칭2", False, {}
        name, _, alias = arg.partition("=")
        name = name.strip()
        alias_l = _items(alias)
        for w in cfg["watchlist"]:
            if w["name"] == name:
                w["alias"] = sorted(set(w["alias"]) | set(alias_l))
                break
        else:
            cfg["watchlist"].append({"name": name, "alias": alias_l})
        return f"👀 Watchlist 추가: {escape(name)}" + (f" ({escape(', '.join(alias_l))})" if alias_l else ""), True, {}

    if cmd == "unwatch":
        before = len(cfg["watchlist"])
        cfg["watchlist"] = [w for w in cfg["watchlist"] if w["name"] != arg.strip()]
        n = before - len(cfg["watchlist"])
        return (f"Watchlist에서 삭제: {escape(arg)}" if n else "해당 항목이 없습니다"), bool(n), {}

    if cmd == "schedule":
        times = _items(arg.replace(" ", ","))
        if not times or any(not TIME_RE.match(t) for t in times):
            return "사용법: /schedule 08:00, 12:00, 18:00 (24시간, 한국시간)", False, {}
        cfg["schedule"]["daily"] = sorted({f"{int(t.split(':')[0]):02d}:{t.split(':')[1]}" for t in times})
        return f"⏰ 정기 보고 시각 변경: {', '.join(cfg['schedule']['daily'])}", True, {}

    if cmd == "pause":
        a = arg.lower().strip()
        if a in ("off", "해제", "0"):
            state["paused_until"] = None
            return "▶️ 알림 재개", False, {}
        mm = re.fullmatch(r"(\d+)\s*([hd])", a)
        if not mm:
            return "사용법: /pause 2h · /pause 1d · /pause off", False, {}
        delta = timedelta(hours=int(mm.group(1))) if mm.group(2) == "h" else timedelta(days=int(mm.group(1)))
        until = now + delta
        state["paused_until"] = until.isoformat()
        return f"⏸ {until:%m/%d %H:%M}까지 정기 보고·즉시 알림 중지 (/now 는 동작)", False, {}

    return f"알 수 없는 명령어: /{escape(cmd)} — /menu 참고", False, {}
