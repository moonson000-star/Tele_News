"""Telegram Bot API (전송·명령어 수신)."""
from __future__ import annotations

import logging
import os
import time

import requests

log = logging.getLogger(__name__)
LIMIT = 4000  # 메시지 최대 4096자, 여유분 확보
RETRY_WAITS = (5, 15, 30)  # 일시 오류 시 재시도 간격(초) — 최대 3회 재시도

COMMANDS = [
    ("menu", "명령어 목록·대시보드 링크"),
    ("settings", "현재 설정 보기"),
    ("now", "지금까지 쌓인 메시지 즉시 요약"),
    ("weekly", "주간 다이제스트 즉시 생성"),
    ("review", "음성 Daily Review 즉시 생성"),
    ("search", "최근 7일 검색: /search 기업명"),
    ("addch", "채널 추가: /addch @채널"),
    ("delch", "채널 삭제: /delch @채널"),
    ("urgent", "긴급 키워드 추가: /urgent 공개매수, 블록딜"),
    ("high", "중요 키워드 추가: /high IPO"),
    ("exclude", "제외 키워드 추가: /exclude 광고"),
    ("kwdel", "키워드 삭제: /kwdel 단어"),
    ("watch", "Watchlist 추가: /watch 회사명 = 별칭1, 별칭2"),
    ("unwatch", "Watchlist 삭제: /unwatch 회사명"),
    ("schedule", "보고 시각: /schedule 08:00, 12:00, 18:00"),
    ("pause", "알림 중지: /pause 2h · 1d · off"),
]


class Bot:
    def __init__(self, token: str, chat_id: str):
        self.base = f"https://api.telegram.org/bot{token}"
        self.chat_id = str(chat_id)

    def _call(self, method: str, **params):
        """일시 오류(네트워크·5xx·429)는 잠시 후 재시도. 토큰·chat_id 오류 같은 4xx는 바로 실패."""
        last = "재시도 초과"
        for attempt in range(len(RETRY_WAITS) + 1):
            wait = RETRY_WAITS[min(attempt, len(RETRY_WAITS) - 1)]
            try:
                r = requests.post(f"{self.base}/{method}", json=params, timeout=30)
            except requests.RequestException as e:
                last = f"네트워크 오류 {type(e).__name__}"
            else:
                try:
                    data = r.json()
                except ValueError:   # 게이트웨이 장애 시 HTML 응답
                    data = {"description": f"HTTP {r.status_code}"}
                if data.get("ok"):
                    return data["result"]
                last = str(data.get("description") or f"HTTP {r.status_code}")
                if r.status_code == 429:
                    wait = min(60, int(data.get("parameters", {}).get("retry_after", wait)))
                elif r.status_code < 500:
                    raise RuntimeError(f"{method}: {last}")
            if attempt < len(RETRY_WAITS):
                log.warning("%s 실패(%s) — %s초 후 재시도 (%s/%s)", method, last, wait, attempt + 1, len(RETRY_WAITS))
                time.sleep(wait)
        raise RuntimeError(f"{method}: {last}")

    def send(self, html: str, chat_id: str | None = None) -> None:
        for part in split_message(html):
            self._call("sendMessage", chat_id=chat_id or self.chat_id, text=part, parse_mode="HTML",
                       link_preview_options={"is_disabled": True})

    def send_voice(self, path, caption: str = "") -> None:
        """음성 메시지(OGG/Opus) 또는 오디오(MP3) 업로드."""
        path = str(path)
        is_ogg = path.endswith(".ogg")
        method, field = ("sendVoice", "voice") if is_ogg else ("sendAudio", "audio")
        with open(path, "rb") as f:
            r = requests.post(f"{self.base}/{method}", data={"chat_id": self.chat_id, "caption": caption[:1000]},
                              files={field: (os.path.basename(path), f)}, timeout=180)
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"{method}: {data.get('description')}")

    def updates(self, offset: int | None) -> list[dict]:
        params = {"timeout": 0, "allowed_updates": ["message"]}
        if offset is not None:
            params["offset"] = offset
        return self._call("getUpdates", **params)

    def set_commands(self) -> None:
        self._call("setMyCommands", commands=[{"command": c, "description": d} for c, d in COMMANDS])


def split_message(html: str, limit: int = LIMIT) -> list[str]:
    """줄 단위로 나눠 4096자 제한을 넘지 않게 분할."""
    parts, cur = [], ""
    for line in html.split("\n"):
        if len(line) > limit:
            line = line[: limit - 1] + "…"
        if len(cur) + len(line) + 1 > limit:
            parts.append(cur.rstrip("\n"))
            cur = ""
        cur += line + "\n"
    if cur.strip():
        parts.append(cur.rstrip("\n"))
    return parts or [""]
