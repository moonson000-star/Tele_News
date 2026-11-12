"""중복 제거(클러스터링)와 키워드·Watchlist 분류. LLM 없이 로컬에서만 처리."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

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


def cluster(msgs: list[dict], threshold: float = 0.55) -> list[Cluster]:
    """같은 기사 URL이거나 본문 유사도가 높으면 하나로 묶음."""
    msgs = sorted(msgs, key=lambda m: m["date"])
    clusters: list[Cluster] = []
    sigs: list[set[str]] = []
    urls: list[set[str]] = []
    for m in msgs:
        sh = shingles(m["text"])
        u = m.get("url") or ""
        placed = False
        for i, c in enumerate(clusters):
            if (u and u in urls[i]) or jaccard(sh, sigs[i]) >= threshold:
                c.msgs.append(m)
                if u:
                    urls[i].add(u)
                placed = True
                break
        if not placed:
            clusters.append(Cluster(msgs=[m]))
            sigs.append(sh)
            urls.append({u} if u else set())
    return clusters


def _contains(text_l: str, word: str) -> bool:
    w = word.lower()
    # 영문 약어(CB, EB, IPO 등)는 단어 경계로 매칭해 오탐을 줄임
    if re.fullmatch(r"[a-z0-9&]+", w):
        return re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", text_l) is not None
    return w in text_l


def classify(clusters: list[Cluster], keywords: dict, watchlist: list[dict]) -> tuple[list[Cluster], list[Cluster]]:
    """(유지 클러스터, 제외 클러스터) 반환. 유지 목록은 tier·시간순 정렬."""
    kept, excluded = [], []
    for c in clusters:
        text_l = "\n".join(m["text"] for m in c.msgs).lower()
        if any(_contains(text_l, w) for w in keywords.get("exclude", [])):
            excluded.append(c)
            continue
        c.watch = [w["name"] for w in watchlist if any(_contains(text_l, x) for x in [w["name"], *w.get("alias", [])])]
        urgent = [w for w in keywords.get("urgent", []) if _contains(text_l, w)]
        high = [w for w in keywords.get("high", []) if _contains(text_l, w)]
        c.tier = "urgent" if urgent else "high" if high else "normal"
        c.matched = urgent or high
        kept.append(c)
    kept.sort(key=lambda c: (TIER_ORDER[c.tier], c.head["date"]))
    return kept, excluded


def first_line(text: str, limit: int = 90) -> str:
    line = next((l.strip() for l in text.splitlines() if l.strip()), "")
    line = URL_RE.sub("", line).strip()
    return line if len(line) <= limit else line[: limit - 1] + "…"
