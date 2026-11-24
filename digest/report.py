"""리포트 생성(LLM 결과 + 로컬 분류 결합) 및 HTML 렌더링."""
from __future__ import annotations

from datetime import datetime
from html import escape

from .analyze import URL_RE, Cluster, first_line
from .llm import SECTIONS, summarize

KDAY = "월화수목금토일"
MAX_LLM_ITEMS = 600   # 요약 엔진에 넘기는 최대 묶음 수(많으면 엔진 쪽에서 나눠 호출)
SECTION_ICON = {"딜·ECM": "📌", "M&A": "🤝", "자본시장·규제": "🏛", "매크로·시장": "🌐", "산업·기업": "🏭", "기타": "🗂"}


def _fmt(d: datetime) -> str:
    return f"{d.month}/{d.day}({KDAY[d.weekday()]}) {d:%H:%M}"


def _links(c: Cluster) -> str:
    h = c.head
    s = f'<a href="{escape(h["link"], quote=True)}">원문</a>'
    if h.get("url"):
        s += f' · <a href="{escape(h["url"], quote=True)}">기사</a>'
    return s


def _chs(c: Cluster) -> str:
    chs = c.channels
    tag = chs[0] if len(chs) == 1 else f"{chs[0]} 외 {len(chs) - 1}"
    return f"[{escape(tag)}]"


def build(
    kept: list[Cluster],
    excluded_count: int,
    raw_count: int,
    max_items: int,
    llm_cfg: dict,
    title: str,
    now: datetime,
    since: datetime | None = None,
    usage: dict | None = None,
    log: list | None = None,
) -> tuple[str, str]:
    """(HTML, provider) 반환. log 리스트를 주면 이번 보고에 실린 항목을 기록(Daily Review 재료)."""
    payload = [
        {"i": i, "p": c.tier, "ch": c.head["ch"], "t": c.head["text"], **({"w": c.weight} if c.weight != "normal" else {})}
        for i, c in enumerate(kept[:MAX_LLM_ITEMS])
    ]
    result, provider = summarize(payload, max_items, llm_cfg, usage)

    used: set[int] = set()
    headline: dict[int, str] = {}
    sections: dict[str, list[tuple[int, str, int]]] = {s: [] for s in SECTIONS}
    overview = ""
    if result:
        overview = result.get("overview", "")
        items = sorted(result.get("items", []), key=lambda x: -int(x.get("importance", 1) or 1))
        for it in items:
            ids = [int(x) for x in it.get("ids", []) if str(x).lstrip("-").isdigit() and 0 <= int(x) < len(kept)]
            ids = [x for x in ids if x not in used]
            if not ids:
                continue
            if sum(len(v) for v in sections.values()) >= max_items:
                break
            sec = it.get("section") if it.get("section") in sections else "기타"
            hl = str(it.get("headline", "")).strip() or first_line(kept[ids[0]].head["text"])
            # 같은 사건으로 LLM이 묶은 클러스터를 합침
            main = ids[0]
            for extra in ids[1:]:
                kept[main].msgs.extend(kept[extra].msgs)
            used.update(ids)
            headline[main] = hl
            sections[sec].append((main, hl, int(it.get("importance", 1) or 1)))

    lines = [f"📊 <b>{escape(title)}</b> · {now.month}/{now.day}({KDAY[now.weekday()]}) {now:%H:%M}"]
    if since:
        lines.append(f"🕒 {_fmt(since)} ~ {_fmt(now)} · 수집 {raw_count}건 → 중복 제거 후 {len(kept) + excluded_count}건")
    else:
        lines.append(f"수집 {raw_count}건 → 중복 제거 후 {len(kept) + excluded_count}건 → 핵심 정리")
    if len(kept) > MAX_LLM_ITEMS:
        lines.append(f"<i>※ 묶음 {len(kept)}개 중 우선순위·최신순 상위 {MAX_LLM_ITEMS}개를 요약 대상으로 사용</i>")
    if overview:
        lines.append(f"<i>{escape(overview)}</i>")

    # Watchlist (로컬 매칭)
    wl = [c for c in kept if c.watch]
    if wl:
        lines += ["", "👀 <b>Watchlist</b>"]
        for c in wl[:15]:
            i = kept.index(c)
            hl = headline.get(i) or first_line(c.head["text"])
            lines.append(f"• <b>{escape(', '.join(c.watch))}</b>: {escape(hl)} {_chs(c)} {_links(c)}")

    # 긴급 키워드: LLM 선택 여부와 무관하게 항상 표시
    urgent = [c for c in kept if c.tier == "urgent"]
    if urgent:
        lines += ["", "🔴 <b>긴급 키워드</b>"]
        for c in urgent[:15]:
            i = kept.index(c)
            hl = headline.get(i) or first_line(c.head["text"])
            lines.append(f"• {escape(hl)} <code>{escape('·'.join(c.matched[:3]))}</code> {_chs(c)} {_links(c)}")

    if result:
        n = 0
        for sec in SECTIONS:
            rows = [r for r in sections[sec] if kept[r[0]].tier != "urgent"]
            if not rows:
                continue
            lines += ["", f"{SECTION_ICON[sec]} <b>{sec}</b>"]
            for idx, hl, imp in rows:
                n += 1
                star = "⭐ " if imp >= 3 else ""
                lines.append(f"{n}. {star}{escape(hl)} {_chs(kept[idx])} {_links(kept[idx])}")
    else:
        # LLM 실패 시: 키워드 우선순위 기반 목록
        rest = [c for c in kept if c.tier != "urgent"][:max_items]
        if rest:
            lines += ["", "📋 <b>주요 메시지</b> <i>(요약 엔진 미사용: 키워드 우선순위 목록)</i>"]
            for n, c in enumerate(rest, 1):
                mark = "🟡 " if c.tier == "high" else ""
                lines.append(f"{n}. {mark}{escape(first_line(c.head['text']))} {_chs(c)} {_links(c)}")

    if log is not None:
        picked: list[tuple[int, str, str, int]] = []   # (idx, section, headline, importance)
        for c in urgent + wl:
            i = kept.index(c)
            picked.append((i, "긴급" if c.tier == "urgent" else "Watchlist", headline.get(i) or first_line(c.head["text"]), 3))
        if result:
            for sec in SECTIONS:
                picked += [(idx, sec, hl, imp) for idx, hl, imp in sections[sec]]
        else:
            picked += [(kept.index(c), "기타", first_line(c.head["text"]), 2 if c.tier == "high" else 1)
                       for c in [c for c in kept if c.tier != "urgent"][:max_items]]
        seen: set[int] = set()
        for idx, sec, hl, imp in picked:
            if idx in seen:
                continue
            seen.add(idx)
            c = kept[idx]
            log.append({"section": sec, "headline": hl, "importance": imp, "tier": c.tier,
                        "channels": c.channels, "link": c.head["link"], "url": c.head.get("url", ""),
                        "excerpt": URL_RE.sub("", c.head["text"])[:400].strip(), "watch": bool(c.watch)})

    shown = len(used | {kept.index(c) for c in wl + urgent}) if result else min(len(kept), max_items + len(urgent))
    lines += ["", f"<i>표시 {shown}건 · 제외 키워드 {excluded_count}건 · 그 외 {max(0, len(kept) - shown)}건 생략 · 엔진: {provider}</i>"]
    return "\n".join(lines), provider


def urgent_alert(c: Cluster) -> str:
    why = c.matched[:3] + c.watch[:3]
    return (f"🚨 <b>즉시 알림</b> <code>{escape('·'.join(why))}</code>\n"
            f"{escape(first_line(c.head['text'], 200))}\n{_chs(c)} {_links(c)}")
