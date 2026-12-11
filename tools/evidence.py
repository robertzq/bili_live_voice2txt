"""采样与结构化证据提取。

- 转写采样：按时间均匀覆盖 + 重要互动窗口优先，避免只保留首尾。
- 弹幕采样：全时段覆盖 + 付费/峰值窗口优先 + 刷屏压缩，保留原始频次统计。
- 证据提取：把长转写切分成时间窗口，由模型输出可追溯的事实 JSON。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Optional

_LINE_TIME = re.compile(r"^\[(\d{2}):(\d{2}):(\d{2})\]\s*(.*)$")
_DANMAKU_KIND = re.compile(r"^\[(\d{2}):(\d{2}):(\d{2})\]\s+\[([^\]]+)\]\s*(.*)$")
_USER_CONTENT = re.compile(r"^(?P<user>.{1,60}?):\s(?P<content>.*)$")
_WEALTH = re.compile(r"(?:财富Lv\.\d+|直播间Lv\.\d+)\s*")
_MEDAL = re.compile(r"\[[^\[\]]*Lv\.\d+\]\s*")


def _seconds(hh: str, mm: str, ss: str) -> int:
    return int(hh) * 3600 + int(mm) * 60 + int(ss)


def _label(seconds: int) -> str:
    seconds %= 24 * 3600
    return f"{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}:{seconds % 60:02d}"


@dataclass
class TimedLine:
    seconds: int
    label: str
    text: str


def parse_timed_lines(text: str) -> list[TimedLine]:
    lines: list[TimedLine] = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        match = _LINE_TIME.match(raw)
        if match:
            seconds = _seconds(match.group(1), match.group(2), match.group(3))
            lines.append(TimedLine(seconds, f"{match.group(1)}:{match.group(2)}:{match.group(3)}", raw))
        else:
            lines.append(TimedLine(-1, "", raw))
    return lines


@dataclass
class SampleResult:
    text: str
    raw_lines: int
    kept_lines: int
    strategy: str = ""
    note: str = ""
    repeats_compressed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_lines": self.raw_lines,
            "kept_lines": self.kept_lines,
            "strategy": self.strategy,
            "note": self.note,
            "repeats_compressed": self.repeats_compressed,
        }


def _window_of(seconds: int, windows: Optional[list[tuple[int, int]]]) -> bool:
    if not windows:
        return False
    return any(start <= seconds < end for start, end in windows)


def sample_transcript(
    text: str,
    limit: int,
    priority_windows: Optional[list[tuple[int, int]]] = None,
) -> SampleResult:
    """按时间均匀采样，优先保留重要互动窗口，保持时间顺序。"""
    lines = parse_timed_lines(text)
    total_chars = sum(len(line.text) + 1 for line in lines)
    if total_chars <= limit:
        return SampleResult(text, len(lines), len(lines), "full", "全文未采样")

    budget = max(limit, 1000)
    priority_budget = int(budget * 0.35) if priority_windows else 0
    priority_indexes: list[int] = []
    if priority_windows:
        used = 0
        for index, line in enumerate(lines):
            if line.seconds >= 0 and _window_of(line.seconds, priority_windows):
                size = len(line.text) + 1
                if used + size > priority_budget:
                    continue
                priority_indexes.append(index)
                used += size
    priority_set = set(priority_indexes)

    rest_indexes = [index for index in range(len(lines)) if index not in priority_set]
    remaining_budget = max(budget - sum(len(lines[i].text) + 1 for i in priority_indexes), 1200)
    buckets = max(4, remaining_budget // 400)
    kept: list[int] = list(priority_indexes)
    for bucket in range(buckets):
        start = int(len(rest_indexes) * bucket / buckets)
        end = int(len(rest_indexes) * (bucket + 1) / buckets)
        used = 0
        for index in rest_indexes[start:end]:
            size = len(lines[index].text) + 1
            if used + size > remaining_budget / buckets:
                break
            kept.append(index)
            used += size
    kept = sorted(set(kept) | {0, len(lines) - 1})

    out: list[str] = []
    previous = -1
    omitted = 0
    for index in kept:
        if previous >= 0 and index - previous > 1:
            omitted += index - previous - 1
        previous = index
    for position, index in enumerate(kept):
        if position and index - kept[position - 1] > 20:
            out.append(f"……（此处省略 {index - kept[position - 1] - 1} 行，采样保留前后文）……")
        out.append(lines[index].text)
    note = (
        f"转写采样：原始 {len(lines)} 行 / 约 {total_chars:,} 字，保留 {len(kept)} 行，"
        f"策略=时间均匀覆盖{'+重要互动窗口' if priority_windows else ''}，省略约 {omitted} 行。"
    )
    return SampleResult(
        text="\n".join(out),
        raw_lines=len(lines),
        kept_lines=len(kept),
        strategy="uniform_time" + ("+event_windows" if priority_windows else ""),
        note=note,
    )


@dataclass
class DanmakuLine:
    seconds: int
    label: str
    kind: str
    raw: str
    user: str = ""
    content: str = ""
    repeat_key: str = ""


def parse_danmaku_lines(text: str) -> list[DanmakuLine]:
    parsed: list[DanmakuLine] = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        match = _DANMAKU_KIND.match(raw)
        if not match:
            parsed.append(DanmakuLine(-1, "", "other", raw, repeat_key=raw.strip()))
            continue
        seconds = _seconds(match.group(1), match.group(2), match.group(3))
        kind = match.group(4).strip()
        rest = match.group(5).strip()
        user = ""
        content = ""
        cleaned = _MEDAL.sub("", _WEALTH.sub("", rest))
        if kind == "弹幕":
            user_content = _USER_CONTENT.match(cleaned)
            if user_content:
                user = user_content.group("user").split()[-1]
                content = user_content.group("content")
            else:
                content = cleaned
        elif kind.startswith("SC"):
            user_content = _USER_CONTENT.match(cleaned)
            if user_content:
                user = user_content.group("user").split()[-1]
                content = user_content.group("content")
        elif kind == "礼物":
            pieces = cleaned.split()
            for index, token in enumerate(pieces):
                if token == "赠送" and index:
                    user = pieces[index - 1]
                    content = " ".join(pieces[index:])
                    break
            content = content or cleaned
        elif kind == "上舰":
            pieces = cleaned.split()
            for index, token in enumerate(pieces):
                if token == "购买" and index:
                    user = pieces[index - 1]
                    content = " ".join(pieces[index:])
                    break
            content = content or cleaned
        elif kind == "进场":
            pieces = cleaned.split()
            user = pieces[0] if pieces else ""
            content = "进入直播间"
        parsed.append(
            DanmakuLine(
                seconds=seconds,
                label=_label(seconds) if seconds >= 0 else "",
                kind=kind,
                raw=raw,
                user=user,
                content=content,
                repeat_key=f"{kind}|{user}|{content}".strip(),
            )
        )
    return parsed


def _anonymize_line(line: DanmakuLine, anon_map: dict[str, str]) -> str:
    text = _WEALTH.sub("", line.raw)
    text = _MEDAL.sub("[粉丝牌] ", text)
    if line.user:
        label = anon_map.get(line.user)
        if not label:
            digest = hashlib.sha1(line.user.encode("utf-8")).hexdigest()[:3].upper()
            label = f"观众{digest}"
        text = text.replace(line.user, label, 1)
    for name in sorted(anon_map, key=len, reverse=True):
        if name and name in text:
            text = text.replace(name, anon_map[name])
    return text


def _collapse_repeats(
    lines: list[DanmakuLine],
) -> tuple[list[DanmakuLine], int]:
    collapsed: list[DanmakuLine] = []
    repeats = 0
    index = 0
    while index < len(lines):
        line = lines[index]
        key = line.repeat_key
        end = index + 1
        while key and end < len(lines) and lines[end].repeat_key == key:
            end += 1
        run = end - index
        if key and run > 3:
            collapsed.append(line)
            repeats += run - 1
        else:
            collapsed.extend(lines[index:end])
        index = end
    return collapsed, repeats


def sample_danmaku(
    text: str,
    limit: int,
    priority_windows: Optional[list[tuple[int, int]]] = None,
    anonymize: bool = False,
    anon_map: Optional[dict[str, str]] = None,
) -> SampleResult:
    """全时段覆盖 + 事件窗口优先 + 刷屏压缩。"""
    raw_lines = parse_danmaku_lines(text)
    lines, repeats = _collapse_repeats(raw_lines)
    anon_map = anon_map or {}
    total_chars = sum(len(line.raw) + 1 for line in lines)
    if total_chars <= limit:
        rendered = [
            _anonymize_line(line, anon_map) if anonymize else line.raw for line in lines
        ]
        body = "\n".join(rendered)
        if repeats:
            body = f"……（已压缩连续刷屏 {repeats} 行；原始频次以数据库统计为准）……\n" + body
        return SampleResult(
            body,
            len(raw_lines),
            len(lines),
            "full",
            f"全文未采样；压缩连续刷屏 {repeats} 行",
            repeats,
        )

    budget = max(limit, 1000)
    priority_budget = int(budget * 0.4) if priority_windows else 0
    priority_indexes: list[int] = []
    if priority_windows:
        used = 0
        for index, line in enumerate(lines):
            if line.seconds >= 0 and _window_of(line.seconds, priority_windows):
                size = len(line.raw) + 1
                if used + size > priority_budget:
                    continue
                priority_indexes.append(index)
                used += size
    priority_set = set(priority_indexes)

    rest_indexes = [index for index in range(len(lines)) if index not in priority_set]
    kept: list[int] = list(priority_indexes)
    remaining_budget = max(budget - sum(len(lines[i].raw) + 1 for i in priority_indexes), 1200)
    buckets = max(6, remaining_budget // 350)
    for bucket in range(buckets):
        start = int(len(rest_indexes) * bucket / buckets)
        end = int(len(rest_indexes) * (bucket + 1) / buckets)
        used = 0
        for index in rest_indexes[start:end]:
            size = len(lines[index].raw) + 1
            if used + size > remaining_budget / buckets:
                break
            kept.append(index)
            used += size
    kept = sorted(set(kept) | {0, len(lines) - 1})

    out: list[str] = []
    if repeats:
        out.append(f"……（已压缩连续刷屏 {repeats} 行；原始频次以数据库统计为准）……")
    for position, index in enumerate(kept):
        line = lines[index]
        if position and index - kept[position - 1] > 30:
            out.append(f"……（此处省略 {index - kept[position - 1] - 1} 行弹幕）……")
        out.append(_anonymize_line(line, anon_map) if anonymize else line.raw)

    note = (
        f"弹幕采样：原始 {len(raw_lines)} 行，压缩连续刷屏 {repeats} 行，"
        f"保留 {len(kept)} 行，策略=时间均匀覆盖"
        f"{'+付费/峰值前后窗口' if priority_windows else ''}；原始频次仍以数据库统计为准。"
    )
    return SampleResult(
        text="\n".join(out),
        raw_lines=len(raw_lines),
        kept_lines=len(kept),
        strategy="uniform_time+event_windows",
        note=note,
        repeats_compressed=repeats,
    )


@dataclass
class EvidenceWindow:
    index: int
    start: str
    end: str
    source: str
    text: str
    raw_chars: int


def build_evidence_windows(text: str, max_chars: int) -> list[EvidenceWindow]:
    lines = parse_timed_lines(text)
    windows: list[EvidenceWindow] = []
    current: list[TimedLine] = []
    size = 0
    for line in lines:
        line_size = len(line.text) + 1
        if current and size + line_size > max_chars:
            windows.append(_make_window(len(windows) + 1, current))
            current = []
            size = 0
        current.append(line)
        size += line_size
    if current:
        windows.append(_make_window(len(windows) + 1, current))
    return windows


def _make_window(index: int, lines: list[TimedLine]) -> EvidenceWindow:
    timed = [line for line in lines if line.seconds >= 0]
    start = timed[0].label if timed else "unknown"
    end = timed[-1].label if timed else "unknown"
    return EvidenceWindow(
        index=index,
        start=start,
        end=end,
        source=f"转写窗口 {index}（{start}-{end}）",
        text="\n".join(line.text for line in lines),
        raw_chars=sum(len(line.text) + 1 for line in lines),
    )


def _coerce_items(payload: dict[str, Any], window: EvidenceWindow, offset: int) -> list[dict[str, Any]]:
    items = payload.get("items")
    if not isinstance(items, list):
        return []
    coerced: list[dict[str, Any]] = []
    for position, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        coerced.append(
            {
                "id": f"E{offset + position + 1:02d}",
                "window": window.index,
                "time": str(item.get("time") or ""),
                "type": str(item.get("type") or "topic"),
                "summary": str(item.get("summary") or "").strip(),
                "quote": str(item.get("quote") or "").strip(),
                "evidence": str(item.get("evidence") or "").strip(),
                "limits": str(item.get("limits") or "").strip(),
            }
        )
    return coerced


def parse_evidence_response(text: str, window: EvidenceWindow, offset: int) -> list[dict[str, Any]]:
    cleaned = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.S)
    candidate = fenced.group(1) if fenced else cleaned
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, dict):
        return []
    return _coerce_items(payload, window, offset)


def dedupe_evidence(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, str]] = set()
    unique: list[dict[str, Any]] = []
    for item in items:
        minute = (item.get("time") or "")[:5]
        key = (item.get("type", ""), minute, item.get("summary", "")[:40])
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


def render_evidence(
    windows: list[dict[str, Any]],
    items: list[dict[str, Any]],
    limits: Optional[list[str]] = None,
) -> str:
    lines: list[str] = ["## 结构化证据（已按时间窗口提取）", ""]
    if not items:
        lines.append("（本期未成功提取结构化证据，以下以原始转写为准。）")
        return "\n".join(lines)
    by_window: dict[int, list[dict[str, Any]]] = {}
    for item in items:
        by_window.setdefault(int(item.get("window") or 0), []).append(item)
    for window in windows:
        index = int(window.get("index") or 0)
        window_items = by_window.get(index) or []
        if not window_items:
            continue
        lines.append(f"### 窗口 {index}：{window.get('start')}–{window.get('end')}")
        for item in window_items:
            time_text = item.get("time") or "时间未知"
            label = f"[{item.get('id')}] {time_text}"
            quote = item.get("quote")
            summary = item.get("summary") or ""
            lines.append(f"- {label}【{item.get('type')}】{summary}" + (f"；原话「{quote}」" if quote else ""))
            if item.get("limits"):
                lines.append(f"  - 证据限制：{item['limits']}")
        lines.append("")
    if limits:
        lines.extend(["### 证据提取限制", ""])
        for limit in limits:
            lines.append(f"- {limit}")
        lines.append("")
    return "\n".join(lines)


def source_hash(
    transcript_paths: list[str],
    danmaku_paths: list[str],
    window: Optional[tuple[datetime, datetime]] = None,
    salt: str = "",
) -> str:
    digest = hashlib.sha256()
    for path in sorted(transcript_paths) + sorted(danmaku_paths):
        try:
            stat = os.stat(path)
            digest.update(f"{path}:{stat.st_size}:{stat.st_mtime_ns}".encode())
        except OSError:
            digest.update(path.encode())
    if window:
        digest.update(str(window[0]).encode())
        digest.update(str(window[1]).encode())
    digest.update(salt.encode())
    return digest.hexdigest()[:16]


def transcript_priority_windows(
    gift_events: list[dict[str, Any]],
    danmaku_peaks: list[dict[str, Any]],
) -> list[tuple[int, int]]:
    windows: list[tuple[int, int]] = []

    def add(clock: str, before: int = 120, after: int = 180) -> None:
        try:
            moment = datetime.strptime(clock, "%H:%M:%S")
        except ValueError:
            return
        base = moment.hour * 3600 + moment.minute * 60 + moment.second
        windows.append((max(0, base - before), min(24 * 3600, base + after)))

    for event in gift_events:
        add(str(event.get("time") or ""))
    for peak in danmaku_peaks:
        start = str(peak.get("window") or "").split("-")[0]
        if start:
            add(f"{start}:00", before=0, after=420)
    return windows


def danmaku_priority_windows(
    gift_events: list[dict[str, Any]],
    danmaku_peaks: list[dict[str, Any]],
) -> list[tuple[int, int]]:
    return transcript_priority_windows(gift_events, danmaku_peaks)
