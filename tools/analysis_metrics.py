"""结构化经营指标统计（只读数据库）。

输出 ``MetricsBundle``，由渲染函数生成 Markdown。所有未知数据标记为
``unknown``，不使用 0 代替。计算口径与 ``sql/schema.sql`` 保持一致。
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Callable, Optional

from bili_profiles import (
    GUARD_NAMES,
    GuardUser,
    fetch_bili_levels,
    fetch_guard_roster,
    fetch_live_user_cards,
)
from bililive.database import DatabaseConfig

MONEY_UNKNOWN = "unknown"


@dataclass
class MetricsBundle:
    available: bool = False
    reason: str = ""
    room_ids: list[str] = field(default_factory=list)
    day: Optional[str] = None
    requested_window: list[str] = field(default_factory=list)
    analysis_window: dict[str, Any] = field(default_factory=dict)
    coverage: dict[str, Any] = field(default_factory=dict)
    totals: dict[str, Any] = field(default_factory=dict)
    gift: dict[str, Any] = field(default_factory=dict)
    guards: dict[str, Any] = field(default_factory=dict)
    super_chat: dict[str, Any] = field(default_factory=dict)
    danmaku: dict[str, Any] = field(default_factory=dict)
    entry: dict[str, Any] = field(default_factory=dict)
    users: dict[str, Any] = field(default_factory=dict)
    hourly: list[dict[str, Any]] = field(default_factory=list)
    five_minute: list[dict[str, Any]] = field(default_factory=list)
    per_minute: list[dict[str, Any]] = field(default_factory=list)
    minute_peak: dict[str, Any] = field(default_factory=dict)
    pay_events: dict[str, Any] = field(default_factory=dict)
    gift_events: list[dict[str, Any]] = field(default_factory=list)
    danmaku_peaks: list[dict[str, Any]] = field(default_factory=list)
    guard_meta: dict[str, Any] = field(default_factory=dict)
    data_quality: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    privacy: str = "self_review"
    privacy_name_map: dict[str, str] = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict[str, Any]:
        from dataclasses import asdict

        payload = asdict(self)
        payload.pop("privacy_name_map", None)
        return payload

    def to_markdown(self) -> str:
        return render_metrics_markdown(self)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _money(value: float) -> str:
    return f"¥{float(value):,.2f}"


def _connect_db():
    config = DatabaseConfig.from_env()
    if not config.enabled:
        return None, "数据库未配置（请在 .env 填写 DB_HOST / DB_DATABASE）"
    try:
        import pymysql
    except ImportError:
        return None, "未安装 PyMySQL，无法统计流水（pip install PyMySQL）"
    try:
        conn = pymysql.connect(
            host=config.host,
            port=config.port,
            user=config.user,
            password=config.password,
            database=config.database,
            charset="utf8mb4",
            autocommit=True,
            connect_timeout=6,
        )
        return conn, ""
    except Exception as exc:  # noqa: BLE001 - 报表要能降级
        return None, f"数据库连接失败：{type(exc).__name__}: {exc}"


def _exact_duplicate_keys(rows: list[tuple], key_indexes: tuple[int, ...]) -> dict[tuple, int]:
    counts: dict[tuple, int] = {}
    for row in rows:
        key = tuple(str(row[i]) for i in key_indexes)
        counts[key] = counts.get(key, 0) + 1
    return {key: count for key, count in counts.items() if count > 1}


def _anon_label(index: int) -> str:
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    if index < len(letters):
        return f"观众{letters[index]}"
    return f"观众{index + 1}"


def _fmt_dt(value: Optional[datetime]) -> Optional[str]:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else None


def collect_metrics_structured(
    room_ids: list[str],
    day: date,
    progress: Optional[Callable[[str], None]] = None,
    start_dt: Optional[datetime] = None,
    end_dt: Optional[datetime] = None,
    anonymize: bool = False,
    fetch_profiles: bool = True,
    transcript_window: Optional[tuple[datetime, datetime]] = None,
) -> MetricsBundle:
    bundle = MetricsBundle(
        room_ids=list(room_ids),
        day=day.isoformat(),
        privacy="benchmark" if anonymize else "self_review",
    )
    if not room_ids:
        bundle.reason = "没有可匹配的房间号，未查询数据库。"
        bundle.unknown = ["全部经营数据"]
        return bundle

    conn, error = _connect_db()
    if conn is None:
        bundle.reason = error
        bundle.unknown = ["全部经营数据"]
        bundle.data_quality.append("数据库不可用，所有经营指标为 unknown，未用 0 代替。")
        return bundle

    if progress:
        progress("📊 正在统计当天流水与互动数据（结构化口径）...")

    day_start = start_dt or datetime.combine(day, time.min)
    day_end = end_dt or (day_start + timedelta(days=1))
    bundle.requested_window = [_fmt_dt(day_start) or "", _fmt_dt(day_end) or ""]
    placeholders = ", ".join(["%s"] * len(room_ids))
    room_params = tuple(room_ids)

    def one(sql: str, params: tuple = ()):
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchone()

    def many(sql: str, params: tuple = ()):
        with conn.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall()

    window_sql = f"room_id IN ({placeholders}) AND timestamp >= %s AND timestamp < %s"
    window_params = room_params + (day_start, day_end)

    guard_users: list[GuardUser] = []
    guard_total: Optional[int] = None
    guard_as_of = datetime.now()
    if fetch_profiles:
        for room_id in room_ids:
            roster, total = fetch_guard_roster(room_id, progress)
            guard_users.extend(roster)
            if total is not None:
                guard_total = (guard_total or 0) + total

    try:
        gift_rows = many(
            f"""
            SELECT id, user_id, username, gift_name, gift_num, gift_price, total_price, timestamp
            FROM gift_records WHERE {window_sql} ORDER BY timestamp, id
            """,
            window_params,
        )
        guard_rows = many(
            f"""
            SELECT id, user_id, username, guard_name, guard_num, price, total_price, timestamp
            FROM guard_records WHERE {window_sql} ORDER BY timestamp, id
            """,
            window_params,
        )
        sc_rows = many(
            f"""
            SELECT id, user_id, username, content, price, timestamp
            FROM super_chat_records WHERE {window_sql} ORDER BY timestamp, id
            """,
            window_params,
        )
        danmu_rows = many(
            f"""
            SELECT id, user_id, username, content, timestamp
            FROM danmu_messages WHERE {window_sql} ORDER BY timestamp, id
            """,
            window_params,
        )

        try:
            db_now, db_utc = one("SELECT NOW(), UTC_TIMESTAMP()")
            db_offset = db_now - db_utc
            local_offset = datetime.now().astimezone().utcoffset() or timedelta(0)
            entry_shift = local_offset - db_offset
            entry_start = day_start - entry_shift
            entry_end = day_end - entry_shift
            entry_row = one(
                f"""
                SELECT COUNT(*), COUNT(DISTINCT user_id), MIN(created_at), MAX(created_at)
                FROM entry_user_records
                WHERE room_id IN ({placeholders})
                  AND created_at >= %s AND created_at < %s
                """,
                room_params + (entry_start, entry_end),
            ) or (0, 0, None, None)
            entry_stats = {
                "count": _safe_int(entry_row[0]),
                "unique_users": _safe_int(entry_row[1]),
                "first": _fmt_dt(entry_row[2] + entry_shift) if entry_row[2] else None,
                "last": _fmt_dt(entry_row[3] + entry_shift) if entry_row[3] else None,
                "timezone_shifted": True,
                "timezone_note": "created_at 为数据库时区，已换算为本地时间显示",
            }
        except Exception as exc:  # noqa: BLE001
            entry_stats = {
                "count": "unknown",
                "unique_users": "unknown",
                "first": None,
                "last": None,
                "error": f"{type(exc).__name__}: {exc}",
            }
            bundle.unknown.append("进场人次")

        guard_gift_overlap = one(
            f"""
            SELECT COUNT(*) FROM gift_records g
            JOIN guard_records d
              ON g.room_id = d.room_id AND g.user_id = d.user_id
             AND ABS(TIMESTAMPDIFF(SECOND, g.timestamp, d.timestamp)) <= 60
            WHERE g.room_id IN ({placeholders})
              AND g.timestamp >= %s AND g.timestamp < %s
            """,
            room_params + (day_start, day_end),
        )
        guard_gift_overlap = _safe_int((guard_gift_overlap or (0,))[0])
    except Exception as exc:  # noqa: BLE001
        bundle.reason = f"数据库查询失败：{type(exc).__name__}: {exc}"
        bundle.unknown = ["全部经营数据"]
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        return bundle
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass

    # ---------------------------------------------------------------- 去重检查
    gift_dup_map = _exact_duplicate_keys(gift_rows, (1, 3, 4, 6, 7))
    gift_dup_rows = sum(count - 1 for count in gift_dup_map.values())
    if gift_dup_rows:
        seen: set[tuple] = set()
        deduped: list[tuple] = []
        for row in gift_rows:
            key = tuple(str(row[i]) for i in (1, 3, 4, 6, 7))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(row)
        gift_rows = deduped
        bundle.data_quality.append(
            f"检测到 {gift_dup_rows} 条完全重复的礼物记录，统计时已去重；建议核对原始数据。"
        )

    danmu_dup_rows = 0
    danmu_seen: set[tuple] = set()
    for row in danmu_rows:
        key = (str(row[1]), str(row[3]), str(row[4]))
        if key in danmu_seen:
            danmu_dup_rows += 1
        danmu_seen.add(key)
    if danmu_dup_rows:
        bundle.data_quality.append(
            f"弹幕表存在 {danmu_dup_rows} 条完全重复记录（可能来自重连补发），弹幕总数按原始行统计。"
        )

    # ---------------------------------------------------------------- 基础汇总
    gift_amount = round(sum(_safe_float(row[6]) for row in gift_rows), 2)
    guard_amount = round(sum(_safe_float(row[6]) for row in guard_rows), 2)
    sc_amount = round(sum(_safe_float(row[4]) for row in sc_rows), 2)
    total_amount = round(gift_amount + guard_amount + sc_amount, 2)

    payer_stats = compute_payer_stats(gift_rows, guard_rows, sc_rows)
    paying_users = payer_stats["paying_users"]
    free_gift_users = payer_stats["free_gift_users"]
    arppu = payer_stats["arppu"]
    top1_share = payer_stats["top1_payer_share"]
    top3_share = payer_stats["top3_payer_share"]

    # 时间范围（真实数据覆盖）
    all_times = [
        row[7]
        for row in gift_rows + guard_rows + sc_rows
        if isinstance(row[-1], datetime)
    ]
    danmu_times = [row[4] for row in danmu_rows if isinstance(row[4], datetime)]
    all_times.extend(danmu_times)
    analysis_start = min(all_times) if all_times else None
    analysis_end = max(all_times) if all_times else None

    bundle.totals = {
        "total": total_amount,
        "gift": gift_amount,
        "guard": guard_amount,
        "super_chat": sc_amount,
        "gift_rows": len(gift_rows),
        "guard_rows": len(guard_rows),
        "sc_rows": len(sc_rows),
        "paying_users": paying_users,
        "free_gift_users": free_gift_users,
        "paying_users_incl_free": paying_users + free_gift_users,
        "arppu": arppu,
        "top1_payer_share": top1_share,
        "top3_payer_share": top3_share,
        "currency": "CNY",
        "income_note": "流水口径，未扣平台分成与税",
    }

    bundle.gift = {
        "amount": gift_amount,
        "rows": len(gift_rows),
        "free_rows": sum(1 for row in gift_rows if _safe_float(row[6]) <= 0),
        "structure": [
            {
                "name": name,
                "num": num,
                "amount": round(amount, 2),
                "face_value": round(face_value, 2),
            }
            for name, num, amount, face_value in _top_gift_structure(gift_rows)
        ],
        "duplicate_rows_removed": gift_dup_rows,
    }

    bundle.guards = {
        "amount": guard_amount,
        "rows": len(guard_rows),
        "structure": [
            {"name": str(row[3]), "num": _safe_int(row[4]), "amount": round(_safe_float(row[6]), 2)}
            for row in guard_rows
        ],
        "roster_size": len(guard_users),
    }

    anon_map = _build_anon_map(danmu_rows, gift_rows, sc_rows) if anonymize else {}
    name_map = (
        _build_name_map(danmu_rows, gift_rows, sc_rows, anon_map) if anonymize else {}
    )
    bundle.privacy_name_map = name_map
    bundle.super_chat = {
        "amount": sc_amount,
        "rows": len(sc_rows),
        "items": [
            {
                "user": anon_map.get(_safe_int(row[1]), "匿名观众") if anonymize else str(row[2]),
                "price": round(_safe_float(row[4]), 2),
                "content": _redact_names(str(row[3] or ""), name_map)[:180],
                "time": _fmt_dt(row[5]),
            }
            for row in sc_rows[:5]
        ],
    }

    bundle.danmaku = {
        "total": len(danmu_rows),
        "active_users": len({_safe_int(row[1]) for row in danmu_rows}),
        "duplicate_rows": danmu_dup_rows,
        "first": _fmt_dt(danmu_times[0]) if danmu_times else None,
        "last": _fmt_dt(danmu_times[-1]) if danmu_times else None,
    }

    bundle.entry = entry_stats
    if guard_gift_overlap:
        bundle.data_quality.append(
            f"检测到 {guard_gift_overlap} 条礼物记录与上舰记录在 60 秒内同用户出现，"
            "可能存在重复记账，请在报告中避免把两者简单相加。"
        )

    # ---------------------------------------------------------------- 用户与画像
    bundle.users = _build_users(
        danmu_rows=danmu_rows,
        gift_rows=gift_rows,
        guard_users=guard_users,
        room_id=room_ids[0],
        anonymize=anonymize,
        anon_map=anon_map,
        fetch_profiles=fetch_profiles,
        progress=progress,
    )
    if bundle.users.get("profiles_missing"):
        bundle.unknown.append("核心用户财富等级 / 账号等级")

    # ---------------------------------------------------------------- 分时统计
    if danmu_rows or gift_rows or guard_rows or sc_rows:
        bundle.hourly, bundle.five_minute, bundle.minute_peak = _time_buckets(
            day_start, day_end, danmu_rows, gift_rows, guard_rows, sc_rows
        )
        bundle.gift_events = _gift_event_contexts(
            gift_rows, danmu_rows, anonymize, anon_map, name_map
        )
        bundle.danmaku_peaks = _danmaku_peak_contexts(
            danmu_rows, gift_rows, guard_rows, sc_rows, anonymize, anon_map, name_map
        )
        bundle.per_minute = _minute_series(
            danmu_rows, gift_rows, guard_rows, sc_rows
        )
        pay_event_keys = {
            (_safe_int(row[1]), str(row[7]))
            for row in gift_rows
            if _safe_float(row[6]) > 0
        }
        pay_event_keys |= {(_safe_int(row[1]), str(row[7])) for row in guard_rows}
        pay_event_keys |= {(_safe_int(row[1]), str(row[5])) for row in sc_rows}
        bundle.pay_events = {
            "count": len(pay_event_keys),
            "definition": "同一用户同一秒的多条礼物合并为一个付费事件",
        }

    # ---------------------------------------------------------------- 覆盖率
    bundle.analysis_window = {
        "start": _fmt_dt(analysis_start),
        "end": _fmt_dt(analysis_end),
        "first_partial_hour": _fmt_dt(day_start),
        "last_partial_hour": _fmt_dt(day_end),
    }
    transcript_start = _fmt_dt(transcript_window[0]) if transcript_window else None
    transcript_end = _fmt_dt(transcript_window[1]) if transcript_window else None
    bundle.coverage = {
        "requested": bundle.requested_window,
        "transcript": {"start": transcript_start, "end": transcript_end},
        "danmaku": {"start": bundle.danmaku["first"], "end": bundle.danmaku["last"]},
        "database": {"start": _fmt_dt(analysis_start), "end": _fmt_dt(analysis_end)},
        "entry": {"start": entry_stats.get("first"), "end": entry_stats.get("last")},
        "transcript_available": bool(transcript_start),
        "danmaku_available": bool(danmu_rows),
        "database_available": True,
        "guard_roster_available": bool(guard_users),
    }
    if transcript_window and analysis_start and transcript_window[0] > analysis_start:
        bundle.data_quality.append(
            "转写日志的起点晚于数据库最早事件，说明开场部分可能未被转写。"
        )
    if danmu_rows and analysis_start and danmu_times[0] > analysis_start + timedelta(minutes=10):
        bundle.data_quality.append(
            "数据库最早事件明显早于第一条弹幕，弹幕覆盖可能不完整。"
        )

    bundle.guard_meta = {
        "available": bool(guard_users),
        "as_of": guard_as_of.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(guard_users),
        "api_total": guard_total,
        "completeness": (
            "unknown"
            if guard_users and (guard_total is None or len(guard_users) < guard_total)
            else ("complete" if guard_users else "unavailable")
        ),
        "source": "B 站 guardTab topList（只读接口）",
        "note": "这是分析时快照，不代表本场在线人数或本场付费人数；benchmark 模式不展示名单。",
    }
    if not guard_users:
        bundle.unknown.append("当前大航海名单")

    if anonymize:
        bundle.data_quality.append(
            "benchmark 模式已对普通观众匿名化，未查询其财富等级、账号等级或个人资料。"
        )

    bundle.available = True
    return bundle


def _build_anon_map(
    danmu_rows: list[tuple], gift_rows: list[tuple], sc_rows: list[tuple]
) -> dict[int, str]:
    gift_totals: dict[int, float] = {}
    for row in gift_rows:
        uid = _safe_int(row[1])
        gift_totals[uid] = gift_totals.get(uid, 0.0) + _safe_float(row[6])
    chat_counts: dict[int, int] = {}
    for row in danmu_rows:
        uid = _safe_int(row[1])
        chat_counts[uid] = chat_counts.get(uid, 0) + 1
    for row in sc_rows:
        uid = _safe_int(row[1])
        gift_totals[uid] = gift_totals.get(uid, 0.0) + _safe_float(row[4])
    ordered = sorted(
        set(gift_totals) | set(chat_counts),
        key=lambda uid: (-gift_totals.get(uid, 0.0), -chat_counts.get(uid, 0), uid),
    )
    return {uid: _anon_label(index) for index, uid in enumerate(ordered)}


def _build_name_map(
    danmu_rows: list[tuple],
    gift_rows: list[tuple],
    sc_rows: list[tuple],
    anon_map: dict[int, str],
) -> dict[str, str]:
    """普通观众昵称 → 匿名代号，用于在文本材料中二次脱敏。"""
    mapping: dict[str, str] = {}
    for row in danmu_rows:
        name = str(row[2] or "").strip()
        if name:
            mapping[name] = anon_map.get(_safe_int(row[1]), "匿名观众")
    for rows, uid_index, name_index in (
        (gift_rows, 1, 2),
        (sc_rows, 1, 2),
    ):
        for row in rows:
            name = str(row[name_index] or "").strip()
            if name:
                mapping[name] = anon_map.get(_safe_int(row[uid_index]), "匿名观众")
    return mapping


def _redact_names(text: str, name_map: dict[str, str]) -> str:
    if not name_map:
        return text
    for name in sorted(name_map, key=len, reverse=True):
        if name and name in text:
            text = text.replace(name, name_map[name])
    return text


def redact_names(text: str, name_map: dict[str, str]) -> str:
    """公开接口：把材料中的普通观众昵称替换为匿名代号。"""
    return _redact_names(text, name_map)


def compute_payer_stats(
    gift_rows: list[tuple],
    guard_rows: list[tuple],
    sc_rows: list[tuple],
) -> dict[str, Any]:
    """纯函数：按 user_id 去重计算付费人数与集中度。"""
    gift_payers: dict[int, float] = {}
    free_gift_uids: set[int] = set()
    for row in gift_rows:
        uid = _safe_int(row[1])
        price = _safe_float(row[6])
        if price > 0:
            gift_payers[uid] = gift_payers.get(uid, 0.0) + price
        else:
            free_gift_uids.add(uid)
    guard_payers = {
        _safe_int(row[1]): _safe_float(row[6])
        for row in guard_rows
        if _safe_float(row[6]) > 0
    }
    sc_payers = {
        _safe_int(row[1]): _safe_float(row[4])
        for row in sc_rows
        if _safe_float(row[4]) > 0
    }
    paying_totals: dict[int, float] = {}
    for source in (gift_payers, guard_payers, sc_payers):
        for uid, amount in source.items():
            paying_totals[uid] = paying_totals.get(uid, 0.0) + amount
    total = round(
        sum(_safe_float(row[6]) for row in gift_rows)
        + sum(_safe_float(row[6]) for row in guard_rows)
        + sum(_safe_float(row[4]) for row in sc_rows),
        2,
    )
    pay_amounts = sorted(paying_totals.values(), reverse=True)
    paying_users = len(paying_totals)
    return {
        "total": total,
        "paying_users": paying_users,
        "free_gift_users": len(free_gift_uids - set(paying_totals)),
        "arppu": round(total / paying_users, 2) if paying_users else 0.0,
        "top1_payer_share": (
            round(pay_amounts[0] / total, 4) if total > 0 and pay_amounts else 0.0
        ),
        "top3_payer_share": (
            round(sum(pay_amounts[:3]) / total, 4) if total > 0 and pay_amounts else 0.0
        ),
    }


def _top_gift_structure(gift_rows: list[tuple], limit: int = 10) -> list[tuple]:
    agg: dict[str, list[float]] = {}
    for row in gift_rows:
        name = str(row[3])
        item = agg.setdefault(name, [0.0, 0.0, 0.0])
        item[0] += _safe_float(row[6])
        item[1] += _safe_int(row[4])
        item[2] += _safe_float(row[5]) * _safe_int(row[4])
    ordered = sorted(agg.items(), key=lambda kv: kv[1][0], reverse=True)[:limit]
    return [(name, int(v[1]), v[0], v[2]) for name, v in ordered]


def _build_users(
    danmu_rows: list[tuple],
    gift_rows: list[tuple],
    guard_users: list[GuardUser],
    room_id: str,
    anonymize: bool,
    anon_map: dict[int, str],
    fetch_profiles: bool,
    progress: Optional[Callable[[str], None]],
) -> dict[str, Any]:
    chat_counts: dict[int, int] = {}
    chat_names: dict[int, str] = {}
    for row in danmu_rows:
        uid = _safe_int(row[1])
        chat_counts[uid] = chat_counts.get(uid, 0) + 1
        chat_names[uid] = str(row[2])
    gift_totals: dict[int, float] = {}
    gift_names: dict[int, str] = {}
    for row in gift_rows:
        uid = _safe_int(row[1])
        gift_totals[uid] = gift_totals.get(uid, 0.0) + _safe_float(row[6])
        gift_names[uid] = str(row[2])

    guard_by_uid = {guard.uid: guard for guard in guard_users}
    guard_by_name = {guard.username: guard for guard in guard_users}

    key_uids: set[int] = set()
    for uid, count in sorted(chat_counts.items(), key=lambda item: item[1], reverse=True)[:8]:
        key_uids.add(uid)
    for uid, amount in sorted(gift_totals.items(), key=lambda item: item[1], reverse=True)[:8]:
        if amount > 0:
            key_uids.add(uid)
    for uid in set(chat_counts) | set(gift_totals):
        name = chat_names.get(uid) or gift_names.get(uid) or ""
        if uid in guard_by_uid or name in guard_by_name:
            key_uids.add(uid)

    order = sorted(
        key_uids,
        key=lambda uid: (-gift_totals.get(uid, 0.0), -chat_counts.get(uid, 0)),
    )
    if anonymize:
        counter = len(set(anon_map.values()))
        for uid in order:
            if uid not in anon_map:
                anon_map[uid] = _anon_label(counter)
                counter += 1

    bili_levels: dict[int, int] = {}
    live_cards: dict[int, Any] = {}
    profiles_missing = False
    if fetch_profiles and not anonymize and room_id and key_uids:
        bili_levels = fetch_bili_levels(sorted(key_uids), progress)
        live_cards = fetch_live_user_cards(room_id, sorted(key_uids), progress)
        profiles_missing = not live_cards and not bili_levels

    rows: list[dict[str, Any]] = []
    for uid in order:
        name = chat_names.get(uid) or gift_names.get(uid) or ""
        guard = guard_by_uid.get(uid) or guard_by_name.get(name)
        if not name and guard is not None:
            name = guard.username
        if not name:
            continue
        display = anon_map.get(uid, name) if anonymize else name
        live_card = live_cards.get(uid)
        guard_name = guard.guard_name if guard else ""
        if not guard_name and live_card is not None:
            for candidate in ("总督", "提督", "舰长"):
                if candidate in live_card.guard_text:
                    guard_name = candidate
                    break
        rows.append(
            {
                "uid": None if anonymize else uid,
                "name": display,
                "guard_name": guard_name or "—",
                "guard_level": guard.guard_level if guard else 0,
                "wealth_level": None if anonymize or live_card is None else live_card.wealth_level,
                "bili_level": None if anonymize else bili_levels.get(uid),
                "medal_level": guard.medal_level if guard else None,
                "chat_count": chat_counts.get(uid, 0),
                "gift_amount": round(gift_totals.get(uid, 0.0), 2),
            }
        )
    rows.sort(key=lambda row: (row["guard_level"] or 99, -row["gift_amount"], -row["chat_count"]))
    return {
        "core": rows,
        "profiles_missing": profiles_missing,
        "profiles_enabled": bool(fetch_profiles and not anonymize),
        "anonymized": anonymize,
    }


def _bucket_key(moment: datetime, minutes: int) -> datetime:
    discard = timedelta(
        minutes=moment.minute % minutes,
        seconds=moment.second,
        microseconds=moment.microsecond,
    )
    return moment - discard


def _minute_series(
    danmu_rows: list[tuple],
    gift_rows: list[tuple],
    guard_rows: list[tuple],
    sc_rows: list[tuple],
) -> list[dict[str, Any]]:
    """完整的 1 分钟粒度序列（弹幕 + 付费事件），用于趋势分析。"""
    danmu: dict[datetime, int] = {}
    for row in danmu_rows:
        ts = row[4]
        if isinstance(ts, datetime):
            minute = ts.replace(second=0, microsecond=0)
            danmu[minute] = danmu.get(minute, 0) + 1
    pay: dict[datetime, set[tuple[int, str]]] = {}
    for rows, uid_index, ts_index, price_index in (
        (gift_rows, 1, 7, 6),
        (guard_rows, 1, 7, 6),
        (sc_rows, 1, 5, 4),
    ):
        for row in rows:
            ts = row[ts_index]
            if not isinstance(ts, datetime) or _safe_float(row[price_index]) <= 0:
                continue
            minute = ts.replace(second=0, microsecond=0)
            pay.setdefault(minute, set()).add(
                (_safe_int(row[uid_index]), ts.strftime("%H:%M:%S"))
            )
    if not danmu and not pay:
        return []
    first = min(list(danmu) + list(pay))
    last = max(list(danmu) + list(pay))
    series: list[dict[str, Any]] = []
    edge = first
    while edge <= last:
        series.append(
            {
                "minute": edge.strftime("%H:%M"),
                "danmaku": danmu.get(edge, 0),
                "pay_events": len(pay.get(edge, ())),
            }
        )
        edge += timedelta(minutes=1)
    return series


def _time_buckets(
    day_start: datetime,
    day_end: datetime,
    danmu_rows: list[tuple],
    gift_rows: list[tuple],
    guard_rows: list[tuple],
    sc_rows: list[tuple],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    danmu_counts: dict[datetime, int] = {}
    danmu_users: dict[datetime, set[int]] = {}
    for row in danmu_rows:
        ts = row[4]
        if not isinstance(ts, datetime):
            continue
        minute = ts.replace(second=0, microsecond=0)
        danmu_counts[minute] = danmu_counts.get(minute, 0) + 1
        danmu_users.setdefault(minute, set()).add(_safe_int(row[1]))

    pay_counts: dict[datetime, int] = {}
    pay_amounts: dict[datetime, float] = {}
    pay_events: dict[datetime, set[tuple[int, str]]] = {}
    pay_users: dict[datetime, set[int]] = {}

    def _record_pay(uid: int, ts: datetime, amount: float) -> None:
        minute = ts.replace(second=0, microsecond=0)
        pay_counts[minute] = pay_counts.get(minute, 0) + 1
        pay_amounts[minute] = pay_amounts.get(minute, 0.0) + amount
        pay_events.setdefault(minute, set()).add((uid, ts.strftime("%H:%M:%S")))
        pay_users.setdefault(minute, set()).add(uid)

    for row in gift_rows:
        ts = row[7]
        if isinstance(ts, datetime):
            _record_pay(_safe_int(row[1]), ts, _safe_float(row[6]))
    for row in guard_rows:
        ts = row[7]
        if isinstance(ts, datetime):
            _record_pay(_safe_int(row[1]), ts, _safe_float(row[6]))
    for row in sc_rows:
        ts = row[5]
        if isinstance(ts, datetime):
            _record_pay(_safe_int(row[1]), ts, _safe_float(row[4]))

    if not danmu_counts and not pay_counts:
        return [], [], {}

    first_minute = min(list(danmu_counts) + list(pay_counts))
    last_minute = max(list(danmu_counts) + list(pay_counts))
    window_start = max(day_start, first_minute)
    window_end = min(day_end, last_minute + timedelta(minutes=1))

    five: dict[datetime, dict[str, Any]] = {}
    edge = window_start.replace(second=0, microsecond=0)
    while edge < window_end:
        five[edge] = {
            "bucket": edge.strftime("%H:%M"),
            "danmaku": 0,
            "active_users": 0,
            "pay_events": 0,
            "amount": 0.0,
            "partial": edge < window_start or edge + timedelta(minutes=5) > window_end,
        }
        edge += timedelta(minutes=5)

    minute_to_five = lambda minute: minute - timedelta(minutes=minute.minute % 5)  # noqa: E731
    five_users: dict[datetime, set[int]] = {}
    for minute, count in danmu_counts.items():
        bucket = five.get(minute_to_five(minute))
        if bucket is not None:
            bucket["danmaku"] += count
            five_users.setdefault(minute_to_five(minute), set()).update(
                danmu_users.get(minute, ())
            )
    for bucket_key, users in five_users.items():
        if bucket_key in five:
            five[bucket_key]["active_users"] = len(users)
    for minute in pay_counts:
        bucket = five.get(minute_to_five(minute))
        if bucket is not None:
            bucket["pay_events"] += len(pay_events.get(minute, ()))
            bucket["amount"] += pay_amounts.get(minute, 0.0)
    five_list = list(five.values())
    for bucket in five_list:
        bucket["amount"] = round(bucket["amount"], 2)

    hourly: dict[datetime, dict[str, Any]] = {}
    hour_edge = window_start.replace(minute=0, second=0, microsecond=0)
    while hour_edge < window_end:
        hourly[hour_edge] = {
            "hour": hour_edge.strftime("%H:00"),
            "danmaku": 0,
            "pay_events": 0,
            "amount": 0.0,
            "unique_pay_users": 0,
            "partial": hour_edge < window_start or hour_edge + timedelta(hours=1) > window_end,
        }
        hour_edge += timedelta(hours=1)
    hour_users: dict[datetime, set[int]] = {}
    for minute, count in danmu_counts.items():
        bucket = hourly.get(minute.replace(minute=0))
        if bucket is not None:
            bucket["danmaku"] += count
    for minute in pay_counts:
        bucket = hourly.get(minute.replace(minute=0))
        if bucket is not None:
            bucket["pay_events"] += len(pay_events.get(minute, ()))
            bucket["amount"] += pay_amounts.get(minute, 0.0)
            hour_users.setdefault(minute.replace(minute=0), set()).update(
                pay_users.get(minute, ())
            )
    hourly_list = list(hourly.values())
    for key, users in hour_users.items():
        if key in hourly:
            hourly[key]["unique_pay_users"] = len(users)
    for bucket in hourly_list:
        bucket["amount"] = round(bucket["amount"], 2)

    peak_minute = max(danmu_counts, key=lambda minute: danmu_counts[minute], default=None)
    minute_peak = {
        "minute": peak_minute.strftime("%H:%M") if peak_minute else None,
        "count": danmu_counts.get(peak_minute, 0) if peak_minute else 0,
        "median_per_min": int(statistics.median(danmu_counts.values())) if danmu_counts else 0,
    }
    return hourly_list, five_list, minute_peak


def _danmu_in_window(
    danmu_rows: list[tuple], start: datetime, end: datetime
) -> list[tuple]:
    return [
        row
        for row in danmu_rows
        if isinstance(row[4], datetime) and start <= row[4] < end
    ]


def _pick_lines(
    rows: list[tuple],
    limit: int = 4,
    anonymize: bool = False,
    anon_map: Optional[dict[int, str]] = None,
    name_map: Optional[dict[str, str]] = None,
) -> list[str]:
    if not rows:
        return []
    if len(rows) <= limit:
        picked = rows
    else:
        step = len(rows) / float(limit)
        picked = [rows[min(len(rows) - 1, int(index * step))] for index in range(limit)]
    lines: list[str] = []
    for row in picked:
        if not isinstance(row[4], datetime):
            continue
        name = (anon_map or {}).get(_safe_int(row[1]), "匿名观众") if anonymize else str(row[2])
        content = _redact_names(str(row[3]), name_map or {})
        lines.append(f"{row[4].strftime('%H:%M:%S')} {name}: {content[:80]}")
    return lines


def _gift_event_contexts(
    gift_rows: list[tuple],
    danmu_rows: list[tuple],
    anonymize: bool,
    anon_map: Optional[dict[int, str]] = None,
    name_map: Optional[dict[str, str]] = None,
) -> list[dict[str, Any]]:
    grouped: dict[tuple[int, datetime], list[tuple]] = {}
    for row in gift_rows:
        ts = row[7]
        if not isinstance(ts, datetime):
            continue
        grouped.setdefault((_safe_int(row[1]), ts), []).append(row)
    ordered = sorted(grouped.items(), key=lambda kv: kv[0][1])
    matters = [
        (key, rows)
        for key, rows in ordered
        if sum(_safe_float(row[6]) for row in rows) > 0
    ]
    if len(matters) > 12:
        step = len(matters) / 12.0
        matters = [matters[min(len(matters) - 1, int(i * step))] for i in range(12)]
    contexts: list[dict[str, Any]] = []
    for key, rows in matters:
        uid, ts = key
        amount = round(sum(_safe_float(row[6]) for row in rows), 2)
        before = _danmu_in_window(danmu_rows, ts - timedelta(seconds=120), ts)
        after = _danmu_in_window(danmu_rows, ts, ts + timedelta(seconds=120))
        contexts.append(
            {
                "time": ts.strftime("%H:%M:%S"),
                "user": (
                    (anon_map or {}).get(uid, "匿名观众")
                    if anonymize
                    else str(rows[0][2])
                ),
                "amount": amount,
                "gifts": [
                    {"name": str(row[3]), "num": _safe_int(row[4]), "amount": round(_safe_float(row[6]), 2)}
                    for row in rows
                ],
                "danmaku_before_120s": len(before),
                "danmaku_after_120s": len(after),
                "samples": _pick_lines(
                    before[-2:] + after[:2],
                    4,
                    anonymize=anonymize,
                    anon_map=anon_map,
                    name_map=name_map,
                ),
            }
        )
    return contexts


def _danmaku_peak_contexts(
    danmu_rows: list[tuple],
    gift_rows: list[tuple],
    guard_rows: list[tuple],
    sc_rows: list[tuple],
    anonymize: bool,
    anon_map: Optional[dict[int, str]] = None,
    name_map: Optional[dict[str, str]] = None,
) -> list[dict[str, Any]]:
    if not danmu_rows:
        return []
    buckets: dict[datetime, int] = {}
    for row in danmu_rows:
        ts = row[4]
        if not isinstance(ts, datetime):
            continue
        bucket = ts - timedelta(minutes=ts.minute % 5, seconds=ts.second, microseconds=ts.microsecond)
        buckets[bucket] = buckets.get(bucket, 0) + 1
    ordered = sorted(buckets.items(), key=lambda kv: kv[1], reverse=True)
    chosen: list[tuple[datetime, int]] = []
    for bucket, count in ordered:
        if all(abs((bucket - other).total_seconds()) >= 300 for other, _ in chosen):
            chosen.append((bucket, count))
        if len(chosen) >= 3:
            break
    peaks: list[dict[str, Any]] = []
    for bucket, count in sorted(chosen):
        start = bucket - timedelta(seconds=120)
        end = bucket + timedelta(minutes=5, seconds=120)
        rows = _danmu_in_window(danmu_rows, start, end)
        pay = [
            row
            for row in gift_rows
            if isinstance(row[7], datetime) and bucket <= row[7] < bucket + timedelta(minutes=5)
        ]
        peaks.append(
            {
                "window": f"{bucket.strftime('%H:%M')}-{(bucket + timedelta(minutes=5)).strftime('%H:%M')}",
                "danmaku": count,
                "danmaku_pm120": len(rows),
                "gift_rows": len(pay),
                "gift_amount": round(sum(_safe_float(row[6]) for row in pay), 2),
                "samples": _pick_lines(
                    rows, 4, anonymize=anonymize, anon_map=anon_map, name_map=name_map
                ),
            }
        )
    return peaks


def render_metrics_markdown(bundle: MetricsBundle) -> str:
    if not bundle.available:
        reason = bundle.reason or "未知原因"
        return (
            "### 经营数据\n\n"
            f"本期未获取到数据库数据：{reason}\n\n"
            "相关经营指标为 unknown，未用 0 代替；内容分析仍可基于转写与弹幕进行。\n"
        )

    lines: list[str] = ["### 经营数据（结构化口径）", ""]
    totals = bundle.totals
    lines.extend(
        [
            "| 指标 | 数值 |",
            "| --- | --- |",
            f"| 总流水（礼物+舰长+SC，未扣分成） | **{_money(totals.get('total', 0))}** |",
            f"| 礼物流水 | {_money(totals.get('gift', 0))}（{totals.get('gift_rows', 0)} 条） |",
            f"| 大航海流水 | {_money(totals.get('guard', 0))}（{totals.get('guard_rows', 0)} 条） |",
            f"| 醒目留言 SC | {_money(totals.get('super_chat', 0))}（{totals.get('sc_rows', 0)} 条） |",
            f"| 付费人数（金额>0，按 user_id 去重） | {totals.get('paying_users', 0)} 人 |",
            f"| 仅免费礼物用户（不计入付费人数） | {totals.get('free_gift_users', 0)} 人 |",
            f"| ARPPU（总流水/付费人数） | {_money(totals.get('arppu', 0))} |",
            (
                f"| 付费集中度 | Top1 占 {totals.get('top1_payer_share', 0):.1%} / "
                f"Top3 占 {totals.get('top3_payer_share', 0):.1%} |"
            ),
            f"| 弹幕条数 | {bundle.danmaku.get('total', 0)} 条 |",
            f"| 弹幕活跃人数 | {bundle.danmaku.get('active_users', 0)} 人 |",
        ]
    )
    entry_count = bundle.entry.get("count", "unknown")
    entry_unique = bundle.entry.get("unique_users", "unknown")
    lines.append(f"| 进场人次 / 进场去重用户 | {entry_count} 人次 / {entry_unique} 人 |")
    lines.append(
        "| 付费事件数 | "
        f"{bundle.pay_events.get('count', 'unknown')}（{bundle.pay_events.get('definition', '')}） |"
    )
    lines.append("")

    lines.extend(["#### 数据覆盖率与口径", "", "| 数据源 | 开始 | 结束 |", "| --- | --- | --- |"])
    coverage = bundle.coverage
    for label, key in (
        ("转写日志", "transcript"),
        ("弹幕", "danmaku"),
        ("数据库事件", "database"),
        ("进场记录", "entry"),
    ):
        block = coverage.get(key) or {}
        lines.append(f"| {label} | {block.get('start') or 'unknown'} | {block.get('end') or 'unknown'} |")
    lines.append("")
    if bundle.guard_meta:
        meta = bundle.guard_meta
        if meta.get("available"):
            lines.append(
                f"- 当前大航海名单：{meta.get('count', 0)} 人，获取时间 {meta.get('as_of')}，"
                f"完整性 {meta.get('completeness')}；{meta.get('note', '')}"
            )
        else:
            lines.append(
                f"- 当前大航海名单：本期未获取（{meta.get('completeness') or 'unavailable'}），"
                "不以 0 人代替；名单也不代表本场在线人数。"
            )
    lines.append(
        "- 口径提醒：流水≠到手收入；进场人次≠独立观众；弹幕活跃≠停留时长；"
        "当前大航海名单≠本场在线人数。"
    )
    lines.append("")

    if bundle.gift.get("structure"):
        lines.extend(
            [
                "#### 礼物结构 Top",
                "",
                "| 礼物 | 数量 | 流水 | 面值合计 |",
                "| --- | ---: | ---: | ---: |",
            ]
        )
        for item in bundle.gift["structure"]:
            lines.append(
                f"| {item['name']} | {item['num']} | {_money(item['amount'])} | "
                f"{_money(item['face_value'])} |"
            )
        if any(item["amount"] != item["face_value"] for item in bundle.gift["structure"]):
            lines.append("")
            lines.append(
                "> 部分礼物「流水」与「面值合计」不一致（盲盒/活动礼物），"
                "流水按实际消费 total_price 统计。"
            )
        lines.append("")

    core = bundle.users.get("core") or []
    if core:
        title = "#### 核心用户（已匿名化）" if bundle.users.get("anonymized") else "#### 核心用户（大航海/活跃/付费）"
        lines.extend(
            [
                title,
                "",
                "| 用户 | 大航海 | 财富等级 | 账号等级 | 弹幕 | 礼物流水 |",
                "| --- | --- | ---: | --- | ---: | ---: |",
            ]
        )
        for row in core[:10]:
            wealth = row["wealth_level"] if row["wealth_level"] is not None else "unknown"
            account = f"Lv.{row['bili_level']}" if row["bili_level"] is not None else "unknown"
            lines.append(
                f"| {row['name']} | {row['guard_name']} | {wealth} | {account} | "
                f"{row['chat_count']} | {_money(row['gift_amount'])} |"
            )
        lines.append("")
        lines.append(
            "> 财富等级/账号等级只描述平台公开等级，不推断现实经济能力；"
            "benchmark 模式不查询普通观众资料。"
        )
        lines.append("")
    elif bundle.users.get("anonymized"):
        lines.append("> 普通观众已匿名化，不展示个人资料。")
        lines.append("")

    if bundle.super_chat.get("items"):
        lines.extend(
            ["#### 醒目留言 Top", "", "| 用户 | 金额 | 内容 | 时间 |", "| --- | ---: | --- | --- |"]
        )
        for item in bundle.super_chat["items"]:
            safe = item["content"].replace("|", "｜").replace("\n", " ")
            lines.append(
                f"| {item['user']} | {_money(item['price'])} | {safe[:100]} | {item['time']} |"
            )
        lines.append("")

    if bundle.hourly:
        lines.extend(
            [
                "#### 分时表现（含礼物+舰长+SC）",
                "",
                "| 时段 | 流水 | 付费事件 | 弹幕 | 完整性 |",
                "| --- | ---: | ---: | ---: | --- |",
            ]
        )
        for row in bundle.hourly:
            partial = "部分时段" if row["partial"] else "完整"
            lines.append(
                f"| {row['hour']} | {_money(row['amount'])} | {row['pay_events']} | "
                f"{row['danmaku']} | {partial} |"
            )
        lines.append("")

    if bundle.five_minute:
        peak_rows = sorted(bundle.five_minute, key=lambda row: row["danmaku"], reverse=True)[:3]
        lines.extend(
            [
                "#### 弹幕峰值 5 分钟窗口",
                "",
                "| 窗口 | 弹幕 | 活跃人数(分钟合计) | 付费事件 | 流水 |",
                "| --- | ---: | ---: | ---: | ---: |",
            ]
        )
        for row in sorted(peak_rows, key=lambda item: item["bucket"]):
            lines.append(
                f"| {row['bucket']} | {row['danmaku']} | {row['active_users']} | "
                f"{row['pay_events']} | {_money(row['amount'])} |"
            )
        lines.append("")

    if bundle.gift_events:
        lines.extend(
            [
                "#### 付费事件前后 120 秒弹幕上下文（仅观察同步关系）",
                "",
                "| 时间 | 用户 | 金额 | 前120秒弹幕 | 后120秒弹幕 |",
                "| --- | --- | ---: | ---: | ---: |",
            ]
        )
        for row in bundle.gift_events[:8]:
            lines.append(
                f"| {row['time']} | {row['user']} | {_money(row['amount'])} | "
                f"{row['danmaku_before_120s']} | {row['danmaku_after_120s']} |"
            )
        lines.append("")

    if bundle.danmaku_peaks:
        lines.extend(["#### 弹幕峰值窗口（含前后 120 秒）", ""])
        for row in bundle.danmaku_peaks:
            lines.append(
                f"- {row['window']}：窗口内 {row['danmaku']} 条，前后 120 秒共 {row['danmaku_pm120']} 条，"
                f"同期礼物 {row['gift_rows']} 条 / {_money(row['gift_amount'])}。"
            )
        lines.append("")

    if bundle.data_quality:
        lines.extend(["#### 数据质量与限制", ""])
        for item in bundle.data_quality:
            lines.append(f"- {item}")
        lines.append("")
    if bundle.unknown:
        lines.extend(
            [
                "#### 未知数据（unknown）",
                "",
                "- " + "；".join(bundle.unknown),
                "",
            ]
        )
    return "\n".join(lines)
