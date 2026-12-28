"""B 站直播间状态查询（只用公开接口，无需登录）。"""

from __future__ import annotations

from dataclasses import dataclass

import requests

API_URL = "https://api.live.bilibili.com/room/v1/Room/get_info"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://live.bilibili.com/",
    "Accept": "application/json",
}


class BiliLiveError(RuntimeError):
    pass


@dataclass
class LiveInfo:
    room_id: str
    title: str
    live_status: int
    live_time: str
    cover: str

    @property
    def session_key(self) -> str | None:
        """本轮直播的唯一标识：开播时间。未开播或时间无效时返回 None。"""
        if self.live_status != 1:
            return None
        t = (self.live_time or "").strip()
        if not t or t.startswith("0000"):
            return None
        return t


def fetch_live_info(room_id: str) -> LiveInfo:
    try:
        r = requests.get(
            API_URL,
            params={"room_id": room_id},
            headers={**HEADERS, "Referer": f"https://live.bilibili.com/{room_id}"},
            timeout=20,
        )
    except requests.RequestException as e:
        raise BiliLiveError(f"请求失败: {e}") from e

    if r.status_code != 200:
        raise BiliLiveError(f"HTTP {r.status_code}: {r.text[:120]}")
    try:
        body = r.json()
    except ValueError as e:
        raise BiliLiveError(f"非 JSON 响应: {r.text[:120]}") from e

    if body.get("code") != 0:
        raise BiliLiveError(
            f"接口返回 code={body.get('code')} msg={body.get('message') or body.get('msg')}"
        )

    data = body.get("data") or {}
    try:
        live_status = int(data.get("live_status") or 0)
    except (TypeError, ValueError):
        live_status = 0

    return LiveInfo(
        room_id=str(data.get("room_id") or room_id),
        title=str(data.get("title") or "").strip(),
        live_status=live_status,
        live_time=str(data.get("live_time") or "").strip(),
        cover=str(data.get("user_cover") or data.get("cover") or "").strip(),
    )
