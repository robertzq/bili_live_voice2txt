"""B 站公开信息查询：大航海名单、直播间财富等级、账号等级。

这些接口都是只读的，失败时返回空结果，报告流程可以继续降级。
"""

from __future__ import annotations

import json
import time as time_module
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import requests

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BILI_CREDENTIAL_FILE = PROJECT_ROOT / ".bili_credential.json"
GUARD_NAMES = {1: "总督", 2: "提督", 3: "舰长"}
BILI_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

_GUARD_CACHE: dict[str, list["GuardUser"]] = {}
_GUARD_TOTAL_CACHE: dict[str, Optional[int]] = {}
_ANCHOR_CACHE: dict[str, int] = {}
_LIVE_CARD_CACHE: dict[tuple[str, int], "LiveUserCard"] = {}
_BILI_LEVEL_CACHE: dict[int, int] = {}


@dataclass
class GuardUser:
    uid: int
    username: str
    guard_level: int
    medal_level: Optional[int] = None

    @property
    def guard_name(self) -> str:
        return GUARD_NAMES.get(self.guard_level, "大航海")


@dataclass
class LiveUserCard:
    uid: int
    username: str
    wealth_level: Optional[int] = None
    guard_text: str = ""


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _bili_cookies() -> dict[str, str]:
    if not BILI_CREDENTIAL_FILE.is_file():
        return {}
    try:
        data = json.loads(BILI_CREDENTIAL_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {
        key: str(data[key])
        for key in ("SESSDATA", "bili_jct", "DedeUserID")
        if data.get(key)
    }


def _bili_headers(room_id: str) -> dict[str, str]:
    return {
        "User-Agent": BILI_USER_AGENT,
        "Referer": f"https://live.bilibili.com/{room_id}",
    }


def fetch_anchor_uid(room_id: str, cookies: Optional[dict[str, str]] = None) -> int:
    if room_id in _ANCHOR_CACHE:
        return _ANCHOR_CACHE[room_id]
    cookies = cookies if cookies is not None else _bili_cookies()
    if not cookies:
        return 0
    try:
        response = requests.get(
            "https://api.live.bilibili.com/room/v1/Room/get_info",
            params={"room_id": room_id},
            headers=_bili_headers(room_id),
            cookies=cookies,
            timeout=8,
        )
        payload = response.json()
        anchor_uid = _safe_int((payload.get("data") or {}).get("uid"))
        if payload.get("code") == 0 and anchor_uid:
            _ANCHOR_CACHE[room_id] = anchor_uid
            return anchor_uid
    except (requests.RequestException, ValueError, OSError):
        pass
    return 0


def fetch_guard_users(
    room_id: str, progress: Optional[Callable[[str], None]] = None
) -> list[GuardUser]:
    """获取当前大航海名单；失败时返回空列表。"""
    return fetch_guard_roster(room_id, progress)[0]


def fetch_guard_roster(
    room_id: str, progress: Optional[Callable[[str], None]] = None
) -> tuple[list[GuardUser], Optional[int]]:
    """返回（名单, 接口声明的总数）。总数不可得时为 None。"""
    if room_id in _GUARD_CACHE:
        return _GUARD_CACHE[room_id], _GUARD_TOTAL_CACHE.get(room_id)
    cookies = _bili_cookies()
    if not cookies:
        _GUARD_CACHE[room_id] = []
        _GUARD_TOTAL_CACHE[room_id] = 0
        return [], 0

    if progress:
        progress("⛵ 正在获取 B 站大航海名单...")

    headers = _bili_headers(room_id)
    guards: dict[int, GuardUser] = {}
    total: Optional[int] = None
    try:
        anchor_uid = fetch_anchor_uid(room_id, cookies)
        if not anchor_uid:
            _GUARD_CACHE[room_id] = []
            _GUARD_TOTAL_CACHE[room_id] = 0
            return [], 0

        for page in range(1, 6):
            response = requests.get(
                "https://api.live.bilibili.com/xlive/app-room/v2/guardTab/topList",
                params={
                    "roomid": room_id,
                    "ruid": anchor_uid,
                    "page": page,
                    "page_size": 50,
                },
                headers=headers,
                cookies=cookies,
                timeout=8,
            )
            payload = response.json()
            if payload.get("code") != 0:
                break
            data = payload.get("data") or {}
            items = list(data.get("top3") or []) + list(data.get("list") or [])
            for item in items:
                uid = _safe_int(item.get("uid"))
                username = str(item.get("username") or "").strip()
                guard_level = _safe_int(item.get("guard_level"))
                if not uid or not username or not guard_level:
                    continue
                medal = item.get("medal_info") or {}
                medal_level = medal.get("medal_level") if isinstance(medal, dict) else None
                guards[uid] = GuardUser(
                    uid=uid,
                    username=username,
                    guard_level=guard_level,
                    medal_level=_safe_int(medal_level) or None,
                )
            info = data.get("info") or {}
            if info.get("num") is not None:
                total = _safe_int(info.get("num"))
            if not items or (total and len(guards) >= total):
                break
    except (requests.RequestException, ValueError, OSError):
        pass

    _GUARD_CACHE[room_id] = list(guards.values())
    _GUARD_TOTAL_CACHE[room_id] = total
    return _GUARD_CACHE[room_id], total


def fetch_live_user_cards(
    room_id: str,
    uids: list[int],
    progress: Optional[Callable[[str], None]] = None,
) -> dict[int, LiveUserCard]:
    """查询用户在直播间的财富等级和大航海身份（只读）。"""
    cards: dict[int, LiveUserCard] = {}
    pending: list[int] = []
    for uid in uids:
        cached = _LIVE_CARD_CACHE.get((room_id, uid))
        if cached is not None:
            cards[uid] = cached
        elif uid not in pending:
            pending.append(uid)

    pending = pending[:15]
    if not pending:
        return cards
    cookies = _bili_cookies()
    if not cookies:
        return cards
    anchor_uid = fetch_anchor_uid(room_id, cookies)
    if not anchor_uid:
        return cards
    if progress:
        progress("🏅 正在查询核心用户的直播间财富等级...")

    headers = _bili_headers(room_id)
    for uid in pending:
        try:
            response = requests.get(
                "https://api.live.bilibili.com/xlive/app-ucenter/v2/card/user",
                params={"uid": uid, "ruid": anchor_uid},
                headers=headers,
                cookies=cookies,
                timeout=6,
            )
            payload = response.json()
        except (requests.RequestException, ValueError, OSError):
            continue
        if payload.get("code") != 0:
            continue
        data = payload.get("data") or {}
        wealth = data.get("wealth_info") or {}
        card = LiveUserCard(
            uid=uid,
            username=str(data.get("uname") or ""),
            wealth_level=_safe_int(wealth.get("level")) or None,
            guard_text=str(data.get("head_text") or ""),
        )
        _LIVE_CARD_CACHE[(room_id, uid)] = card
        cards[uid] = card
        time_module.sleep(0.1)
    return cards


def fetch_bili_levels(
    uids: list[int], progress: Optional[Callable[[str], None]] = None
) -> dict[int, int]:
    """查询核心用户的 B 站账号等级（不是直播间等级）。"""
    levels: dict[int, int] = {}
    pending: list[int] = []
    for uid in uids:
        if uid in _BILI_LEVEL_CACHE:
            levels[uid] = _BILI_LEVEL_CACHE[uid]
        elif uid not in pending:
            pending.append(uid)

    pending = pending[:15]
    if not pending:
        return levels
    if progress:
        progress("👤 正在查询核心用户的 B 站等级...")

    cookies = _bili_cookies()
    headers = {
        "User-Agent": BILI_USER_AGENT,
        "Referer": "https://live.bilibili.com/",
    }
    for uid in pending:
        try:
            response = requests.get(
                "https://api.bilibili.com/x/web-interface/card",
                params={"mid": uid},
                headers=headers,
                cookies=cookies or None,
                timeout=6,
            )
            payload = response.json()
        except (requests.RequestException, ValueError, OSError):
            continue
        if payload.get("code") == -799:
            break
        if payload.get("code") != 0:
            continue
        card = (payload.get("data") or {}).get("card") or {}
        level = (card.get("level_info") or {}).get("current_level")
        if level is None:
            continue
        level = _safe_int(level, -1)
        if level >= 0:
            _BILI_LEVEL_CACHE[uid] = level
            levels[uid] = level
        time_module.sleep(0.12)
    return levels
