"""중복 제거(클러스터링)와 키워드·Watchlist 분류. LLM 없이 로컬에서만 처리."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

URL_RE = re.compile(r"https?://\S+")
NON_WORD_RE = re.compile(r"[^0-9A-Za-z가-힣]+")

TIER_ORDER = {"urgent": 0, "high": 1, "normal": 2}


def normalize(text: str) -> str:
    t = URL_RE.sub(" ", text)
    t = NON_WORD_RE.sub("", t).lower()
    return t


def shingles(text: str, n: int = 3) -> set[str]:
    t = normalize(text)[:600]
    if len(t) <= n:
        return {t} if t else set()
    return {t[i : i + n] for i in range(len(t) - n + 1)}


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


@dataclass
class Cluster:
    msgs: list[dict]                      # 첫 원소가 대표(가장 이른 메시지)
    tier: str = "normal"
    matched: list[str] = field(default_factory=list)   # 매칭된 키워드
    watch: list[str] = field(default_factory=list)     # 매칭된 watchlist 이름
    weight: str = "normal"                             # 채널 가중치(high/normal/low)

    @property
    def head(self) -> dict:
        return self.msgs[0]

    @property
    def channels(self) -> list[str]:
        out: list[str] = []
        for m in self.msgs:
            if m["ch"] not in out:
                out.append(m["ch"])
        return out

    @property
    def keys(self) -> list[str]:
        return [m["key"] for m in self.msgs]


CAPTION_MAX = 40   # 이보다 짧은 메시지는 차트·이미지 캡션으로 보고 관련 긴 글에 합침


def containment(small: set[str], big: set[str]) -> float:
    return len(small & big) / len(small) if small else 0.0


def cluster(msgs: list[dict], threshold: float = 0.55, caption_threshold: float = 0.6) -> list[Cluster]:
    """같은 기사 URL이거나 본문 유사도가 높으면 하나로 묶음.

    그 뒤, 짧은 캡션 단독 묶음(예: '지엔씨에너지 수주잔고 추이')은 같은 채널·6시간 이내 글 중
    캡션 내용을 대부분 포함하는 묶음에 합친다(다른 채널 장문 브리핑이 단신을 흡수하지 않도록 같은 채널로 제한).
    """
    msgs = sorted(msgs, key=lambda m: m["date"])
    clusters: list[Cluster] = []
    sigs: list[set[str]] = []
    urls: list[set[str]] = []
    for m in msgs:
        sh = shingles(m["text"])
        u = m.get("url") or ""
        for i, c in enumerate(clusters):
            if (u and u in urls[i]) or jaccard(sh, sigs[i]) >= threshold:
                c.msgs.append(m)
                if u:
                    urls[i].add(u)
                break
        else:
            clusters.append(Cluster(msgs=[m]))
            sigs.append(sh)
            urls.append({u} if u else set())

    def is_caption(c: Cluster) -> bool:
        return len(c.msgs) == 1 and not c.head.get("url") and len(normalize(c.head["text"])) < CAPTION_MAX

    full = [(i, sigs[i] | set().union(*(shingles(m["text"]) for m in c.msgs))) for i, c in enumerate(clusters)]
    drop: set[int] = set()
    for i, c in enumerate(clusters):
        if not is_caption(c):
            continue
        m, sh = c.head, sigs[i]
        best, score = None, 0.0
        for j, big in full:
            if j == i or j in drop or is_caption(clusters[j]):
                continue
            if not any(x["ch"] == m["ch"] and _hours_apart(x["date"], m["date"]) <= 6 for x in clusters[j].msgs):
                continue
            sc = containment(sh, big)
            if sc > score:
                best, score = j, sc
        if best is not None and score >= caption_threshold:
            clusters[best].msgs.append(m)
            drop.add(i)
    return [c for i, c in enumerate(clusters) if i not in drop]


def _hours_apart(a: str, b: str) -> float:
    return abs((datetime.fromisoformat(a) - datetime.fromisoformat(b)).total_seconds()) / 3600


def _contains(text_l: str, word: str) -> bool:
    w = word.lower()
    # 영문 약어(CB, EB, IPO 등)는 단어 경계로 매칭해 오탐을 줄임
    if re.fullmatch(r"[a-z0-9&]+", w):
        return re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", text_l) is not None
    return w in text_l


WEIGHT_ORDER = {"high": 0, "normal": 1, "low": 2}


HEADER_ONLY_RE = re.compile(r"^[\W_]*[\[(<【].*[\])>】][\W_]*$")


def headline(text: str) -> str:
    """제목으로 볼 부분: URL을 뺀 첫 줄. 첫 줄이 '[증권사 애널리스트]'처럼 괄호 머리말뿐이면 둘째 줄까지."""
    lines = [l for l in (URL_RE.sub("", x).strip() for x in text.splitlines()) if l]
    if not lines:
        return ""
    head = lines[:2] if HEADER_ONLY_RE.match(lines[0]) and len(lines) > 1 else lines[:1]
    return "\n".join(head).lower()


def classify(clusters: list[Cluster], keywords: dict, watchlist: list[dict],
             channels: list[dict] | None = None) -> tuple[list[Cluster], list[Cluster]]:
    """(유지 클러스터, 제외 클러스터) 반환. 유지 목록은 tier → 채널 가중치 → 시간순 정렬.

    - 공통 제외 키워드: 묶음 전체 텍스트 기준
    - 채널별 제외 키워드: 그 채널 메시지에만 적용 (묶음에서 해당 메시지만 빠지고, 남는 게 없으면 제외)
    - 긴급 키워드: urgent_headline_only가 켜져 있으면 각 메시지의 제목(첫 두 줄)에서만 매칭
    """
    rules = {c["id"].lower(): c for c in (channels or [])}
    headline_only = keywords.get("urgent_headline_only", True)
    kept, excluded = [], []
    for c in clusters:
        msgs = [m for m in c.msgs
                if not any(_contains(m["text"].lower(), w) for w in rules.get(m["ch"].lower(), {}).get("exclude", []))]
        if not msgs:
            excluded.append(c)
            continue
        c.msgs = msgs
        text_l = "\n".join(m["text"] for m in c.msgs).lower()
        if any(_contains(text_l, w) for w in keywords.get("exclude", [])):
            excluded.append(c)
            continue
        c.watch = [w["name"] for w in watchlist if any(_contains(text_l, x) for x in [w["name"], *w.get("alias", [])])]
        urgent_src = "\n".join(headline(m["text"]) for m in c.msgs) if headline_only else text_l
        urgent = [w for w in keywords.get("urgent", []) if _contains(urgent_src, w)]
        high = [w for w in keywords.get("high", []) if _contains(text_l, w)]
        c.tier = "urgent" if urgent else "high" if high else "normal"
        c.matched = urgent or high
        c.weight = min((rules.get(m["ch"].lower(), {}).get("weight", "normal") for m in c.msgs),
                       key=lambda w: WEIGHT_ORDER.get(w, 1))
        kept.append(c)
    # 같은 등급·가중치 안에서는 최신순 (메시지가 많이 쌓였을 때 최신 뉴스가 뒤로 밀리지 않도록)
    kept.sort(key=lambda c: max(m["date"] for m in c.msgs), reverse=True)
    kept.sort(key=lambda c: (TIER_ORDER[c.tier], WEIGHT_ORDER.get(c.weight, 1)))
    return kept, excluded


def first_line(text: str, limit: int = 90) -> str:
    lines = [URL_RE.sub("", l).strip() for l in text.splitlines()]
    line = next((l for l in lines if l), "") or (URL_RE.search(text).group(0) if URL_RE.search(text) else "")
    return line if len(line) <= limit else line[: limit - 1] + "…"
