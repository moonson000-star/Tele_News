"""t.me/s/<channel> 웹 미리보기 수집기."""
from __future__ import annotations

import time
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
BASE = "https://t.me/s/{ch}"


@dataclass
class Message:
    ch: str
    id: int
    date: str          # ISO8601 UTC
    text: str
    link: str          # t.me 원문 링크
    url: str = ""      # 본문 내 첫 외부 링크(기사 원문)

    @property
    def key(self) -> str:
        return f"{self.ch}/{self.id}"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["key"] = self.key
        return d


class ChannelUnavailable(Exception):
    """미리보기가 막혔거나 없는 채널."""


def parse_page(html: str, ch: str) -> list[Message]:
    soup = BeautifulSoup(html, "html.parser")
    out: list[Message] = []
    for node in soup.select("div.tgme_widget_message[data-post]"):
        post = node.get("data-post", "")
        try:
            pch, pid = post.rsplit("/", 1)
            mid = int(pid)
        except ValueError:
            continue
        text_node = node.select_one("div.tgme_widget_message_text")
        if text_node is None:
            # 사진·영상만 있는 메시지는 캡션이 없으면 건너뜀
            continue
        for br in text_node.find_all("br"):
            br.replace_with("\n")
        text = text_node.get_text().strip()
        if not text:
            continue
        url = ""
        for a in text_node.find_all("a", href=True):
            href = a["href"]
            if href.startswith("http") and "t.me/" not in href:
                url = href
                break
        t = node.select_one("a.tgme_widget_message_date time[datetime]") or node.select_one("time[datetime]")
        date = t["datetime"] if t else datetime.now(timezone.utc).isoformat()
        out.append(Message(ch=ch, id=mid, date=_to_utc_iso(date), text=text, link=f"https://t.me/{pch}/{mid}", url=url))
    return out


def _to_utc_iso(s: str) -> str:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc).isoformat()
    except ValueError:
        return datetime.now(timezone.utc).isoformat()


def _get(session: requests.Session, url: str) -> str:
    r = session.get(url, headers={"User-Agent": UA, "Accept-Language": "ko,en;q=0.8"}, timeout=20, allow_redirects=True)
    r.raise_for_status()
    return r.text


def fetch_channel(
    ch: str,
    last_id: int | None,
    lookback_hours: int = 12,
    max_pages: int = 10,
    session: requests.Session | None = None,
    fetch=None,
    sleep: float = 1.0,
    now: datetime | None = None,
) -> list[Message]:
    """last_id 이후의 새 메시지를 오래된 순으로 반환.

    last_id가 없으면(첫 수집) lookback_hours 이내 메시지만.
    """
    session = session or requests.Session()
    fetch = fetch or (lambda url: _get(session, url))
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(hours=lookback_hours)
    collected: dict[int, Message] = {}
    url = BASE.format(ch=ch)
    for page in range(max_pages):
        html = fetch(url)
        msgs = parse_page(html, ch)
        if not msgs:
            if page == 0:
                raise ChannelUnavailable(ch)
            break
        done = False
        for m in msgs:
            if last_id is not None and m.id <= last_id:
                done = True
                continue
            if last_id is None and datetime.fromisoformat(m.date) < cutoff:
                done = True
                continue
            collected[m.id] = m
        oldest = min(m.id for m in msgs)
        if done or oldest <= 1:
            break
        url = BASE.format(ch=ch) + f"?before={oldest}"
        if sleep:
            time.sleep(sleep)
    return [collected[k] for k in sorted(collected)]


def channel_exists(ch: str, fetch=None) -> bool:
    try:
        html = (fetch or (lambda u: _get(requests.Session(), u)))(BASE.format(ch=ch))
    except requests.RequestException:
        return False
    soup = BeautifulSoup(html, "html.parser")
    return soup.select_one("div.tgme_widget_message[data-post]") is not None
