"""报告质量检查：程序规则优先，可选独立模型审核。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional

MONEY_RE = re.compile(r"¥\s*([0-9][0-9,]*(?:\.[0-9]+)?)")
CLOCK_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?\b")
QUOTE_RE = re.compile(r"「([^」]{4,120})」")
_NORMALIZE_RE = re.compile(r"[\s，。！？、,.!?；;：:「」“”\"'（）()\[\]【】~～…—\-]")
_ANON_RE = re.compile(r"(?:观众[A-Z0-9]{0,4}|某观众|匿名观众)")
CAUSAL_RE = re.compile(
    r"(因为.{0,30}(所以|导致|才)|导致了|造成(?:了)?(?:增长|流失|付费|转化|人气|收入|下降|上升|关注)"
    r"|说明.{0,12}(一定|必然|就是)|必然导致|证明了)"
)
GROWTH_RE = re.compile(r"(一定|必然|保证|肯定).{0,8}(增长|翻倍|涨|提升)|增长\s*\d+\s*%")
WEALTH_LEVEL_RE = re.compile(r"财富\s*(?:等级)?\s*(?:Lv\.?)?\s*\d{1,3}")
METRIC_TAGS = ("【FACT】", "【OBSERVATION】", "【HYPOTHESIS】", "【RECOMMENDATION】")

REQUIRED_SECTIONS = {
    "self_review": [
        "内容亮点",
        "经营数据",
        "内容与节奏",
        "社区互动",
        "精彩片段",
        "核心问题",
        "下一场可验证实验",
        "风险及数据限制",
    ],
    "benchmark": [
        "核心发现",
        "直播内容结构",
        "主播能力拆解",
        "关键互动案例",
        "社区互动机制",
        "经营特点",
        "可迁移经验",
        "不宜直接复制的做法",
        "委托方下一场实验",
        "研究限制",
    ],
}


@dataclass
class ValidationIssue:
    level: str
    category: str
    detail: str
    suggestion: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "level": self.level,
            "category": self.category,
            "detail": self.detail,
            "suggestion": self.suggestion,
        }


@dataclass
class ValidationResult:
    passed: bool = True
    issues: list[ValidationIssue] = field(default_factory=list)
    mode: str = "self_review"
    llm_reviewed: bool = False

    def add(self, level: str, category: str, detail: str, suggestion: str = "") -> None:
        self.issues.append(ValidationIssue(level, category, detail, suggestion))
        if level == "critical":
            self.passed = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "mode": self.mode,
            "llm_reviewed": self.llm_reviewed,
            "issues": [issue.to_dict() for issue in self.issues],
        }


def _allowed_numbers(materials: str) -> set[float]:
    allowed: set[float] = set()
    for raw in re.findall(r"[0-9][0-9,]*(?:\.[0-9]+)?", materials):
        try:
            allowed.add(round(float(raw.replace(",", "")), 2))
        except ValueError:
            continue
    return allowed


def _normalize_for_match(text: str) -> str:
    return _NORMALIZE_RE.sub("", text).lower()


def _quote_traceability_issues(report: str, materials: str) -> list[str]:
    if not materials.strip():
        return []
    haystack = _normalize_for_match(materials)
    missing: list[str] = []
    for quote in QUOTE_RE.findall(report):
        if re.search(r"(XX|YY|X\s*的|Y\s*的|…|\.\.\.|\+|—|→)", quote):
            continue
        needle = _normalize_for_match(quote)
        if len(needle) < 4:
            continue
        if needle in haystack:
            continue
        # 匿名化后的人名无法逐字回溯，去掉代号再比对
        deidentified = _ANON_RE.sub("", needle)
        if len(deidentified) >= 4 and deidentified in haystack:
            continue
        # 允许引号内夹带时间戳或“某观众”等转述
        core = re.sub(r"^\d{1,2}:\d{2}(?::\d{2})?", "", deidentified)
        if len(core) >= 4 and core in haystack:
            continue
        if deidentified != needle:
            # 含匿名代号，无法逐字回溯，不判为编造
            continue
        missing.append(quote.strip()[:60])
    return list(dict.fromkeys(missing))[:5]


def _clock_seconds(value: str) -> Optional[int]:
    match = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", value.strip())
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2))
    second = int(match.group(3) or 0)
    return hour * 3600 + minute * 60 + second


def _window_seconds(window: Optional[tuple[datetime, datetime]]) -> Optional[tuple[int, int]]:
    if not window:
        return None
    start, end = window
    return (
        start.hour * 3600 + start.minute * 60 + start.second,
        end.hour * 3600 + end.minute * 60 + end.second,
    )


def validate_report(
    report: str,
    metrics_markdown: str,
    mode: str,
    window: Optional[tuple[datetime, datetime]] = None,
    finish_reason: Optional[str] = None,
    forbidden_terms: Optional[list[str]] = None,
    max_tokens: Optional[int] = None,
    materials_text: Optional[str] = None,
) -> ValidationResult:
    result = ValidationResult(mode=mode)
    text = report or ""

    if not text.strip():
        result.add("critical", "structure", "报告为空。", "重新生成报告。")
        return result

    # 1. 截断检查
    if finish_reason == "length":
        result.add(
            "critical",
            "truncation",
            "模型输出因 max_tokens 被截断，报告可能缺少结尾章节。",
            f"提高 max_tokens（当前 {max_tokens or 'unknown'}）或缩短输入后重试。",
        )
    if mode in REQUIRED_SECTIONS:
        missing = [title for title in REQUIRED_SECTIONS[mode] if title not in text]
        if missing:
            result.add(
                "warning",
                "structure",
                "报告缺少章节：" + "、".join(missing),
                "检查提示词或模型是否按结构输出。",
            )

    # 2. Mermaid
    for block in re.findall(r"```mermaid(.*?)```", text, re.S):
        if "mindmap" not in block:
            result.add("warning", "structure", "Mermaid 代码块未使用 mindmap 类型。", "改为 mindmap。")
    if text.count("```") % 2 == 1:
        result.add("critical", "structure", "Markdown 代码块围栏数量不成对，渲染可能失败。", "补齐代码块围栏。")

    # 3. 数字一致性
    allowed = _allowed_numbers(metrics_markdown)
    unknown_money: list[str] = []
    for raw in MONEY_RE.findall(text):
        try:
            value = round(float(raw.replace(",", "")), 2)
        except ValueError:
            continue
        if value < 0.01:
            continue
        if value not in allowed and not any(abs(value - item) <= 0.01 for item in allowed):
            unknown_money.append(raw)
    if unknown_money:
        preview = "、".join(dict.fromkeys(unknown_money))[:200]
        result.add(
            "warning",
            "number",
            f"报告出现材料中未直接出现的金额：{preview}。",
            "核对该金额是否为材料中数字的合理合计；无法核对时改为引用原始数字。",
        )

    # 4. 原话可追溯
    quote_missing = _quote_traceability_issues(
        text, materials_text if materials_text is not None else metrics_markdown
    )
    if quote_missing:
        result.add(
            "warning",
            "quote",
            "以下引号原话未能在材料中直接找到：" + "；".join(quote_missing),
            "核对原话与时间戳；转写误差导致时标注「转写可能不准」。",
        )

    # 5. 时间窗口
    span = _window_seconds(window)
    if span:
        start, end = span
        now = datetime.now()
        now_seconds = now.hour * 3600 + now.minute * 60 + now.second
        outside: list[str] = []
        for hour, minute, second in CLOCK_RE.findall(text):
            seconds = int(hour) * 3600 + int(minute) * 60 + int(second or 0)
            # 忽略「13:00」这类整点分桶标签
            if not second and minute == "00":
                continue
            # 允许报告生成/名单快照时间（与当前时间相差 90 分钟内）
            if min(abs(seconds - now_seconds), 24 * 3600 - abs(seconds - now_seconds)) <= 5400:
                continue
            if seconds < start - 60 or seconds > end + 60:
                outside.append(f"{hour}:{minute}" + (f":{second}" if second else ""))
        if outside:
            result.add(
                "warning",
                "number",
                "报告时间戳超出分析窗口：" + "、".join(dict.fromkeys(outside))[:120],
                "确认是否为笔误；引用时间应落在分析窗口内。",
            )

    # 5. 因果与增长承诺
    for match in CAUSAL_RE.finditer(text):
        result.add(
            "warning",
            "causality",
            f"疑似因果断言：{match.group(0)[:40]}",
            "改为【OBSERVATION】同期关系，或标注【HYPOTHESIS】并说明需验证。",
        )
    for match in GROWTH_RE.finditer(text):
        result.add(
            "warning",
            "causality",
            f"疑似增长承诺：{match.group(0)[:40]}",
            "删除承诺，改为可验证实验与观察指标。",
        )

    # 6. 结论标签
    if not any(tag in text for tag in METRIC_TAGS):
        result.add(
            "warning",
            "structure",
            "报告没有使用 FACT/OBSERVATION/HYPOTHESIS/RECOMMENDATION 标签。",
            "按提示词要求给重要结论加标签。",
        )

    # 7. 模式与隐私
    if mode == "benchmark":
        if "委托方" not in text:
            result.add(
                "warning",
                "scope",
                "benchmark 报告没有明确站在委托方视角。",
                "补充委托方视角与可迁移实验。",
            )
        if "下一场整改" in text or "整改方案" in text:
            result.add(
                "warning",
                "scope",
                "benchmark 报告出现针对被分析主播的整改表述。",
                "改为委托方可迁移的做法与实验。",
            )
        if "财富Lv" in text or WEALTH_LEVEL_RE.search(text):
            result.add(
                "critical",
                "privacy",
                "benchmark 报告出现财富等级信息。",
                "删除普通观众的财富等级描述。",
            )
        for term in forbidden_terms or []:
            if term and len(term) >= 2 and term in text:
                result.add(
                    "critical",
                    "privacy",
                    f"benchmark 报告出现未匿名化的观众名：{term}",
                    "使用匿名代号，不传递普通观众身份信息。",
                )
    if mode == "self_review" and "委托方下一场实验" in text:
        result.add("warning", "scope", "self_review 报告出现 benchmark 章节。", "按模式修正章节。")

    return result


def parse_llm_validation(text: str, result: ValidationResult) -> ValidationResult:
    cleaned = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.S)
    candidate = fenced.group(1) if fenced else cleaned
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError:
        result.add("warning", "other", "独立模型审核返回的不是合法 JSON。", "跳过本次语义审核。")
        return result

    issues = payload.get("issues") or []
    for item in issues if isinstance(issues, list) else []:
        if not isinstance(item, dict):
            continue
        level = str(item.get("level") or "warning")
        if level not in {"critical", "warning", "info"}:
            level = "warning"
        result.add(
            level,
            str(item.get("category") or "other"),
            str(item.get("detail") or ""),
            str(item.get("suggestion") or ""),
        )
    result.llm_reviewed = True
    if payload.get("pass") is False and not any(i.level == "critical" for i in result.issues):
        result.passed = False
    return result


def llm_validate(
    report: str,
    materials: str,
    mode: str,
    call_chat: Callable[[str, str], str],
) -> ValidationResult:
    """可选：独立模型做语义与边界审核。call_chat(prompt, system_prompt) -> str"""
    from prompt_library import load_prompt

    result = ValidationResult(mode=mode)
    prompt = (
        f"分析模式：{mode}\n\n"
        f"# 报告正文\n{report[:20000]}\n\n"
        f"# 数据与证据材料\n{materials[:40000]}"
    )
    try:
        response = call_chat(prompt, load_prompt("report_validation"))
    except Exception as exc:  # noqa: BLE001 - 审核失败不应阻断主流程
        result.add("warning", "other", f"独立模型审核失败：{type(exc).__name__}: {exc}")
        return result
    return parse_llm_validation(response, result)
