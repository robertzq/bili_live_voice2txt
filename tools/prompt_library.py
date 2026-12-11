"""Prompt 加载与渲染。

所有提示词放在 tools/prompts/ 下，按分析模式拆分。渲染占位符使用 {{name}}
（不使用 str.format，避免提示词中的 JSON 花括号需要转义）。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Iterable

PROMPT_DIR = Path(__file__).resolve().parent / "prompts"

# 提示词结构变化时手动递增，用于缓存失效判断。
PROMPT_SCHEMA_VERSION = 2

_PLACEHOLDER = re.compile(r"\{\{([a-zA-Z0-9_]+)\}\}")


class PromptError(RuntimeError):
    pass


_CACHE: dict[str, str] = {}


def load_prompt(name: str) -> str:
    if name in _CACHE:
        return _CACHE[name]
    path = PROMPT_DIR / (name if name.endswith(".md") else f"{name}.md")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PromptError(f"无法读取提示词 {path}: {exc}") from exc
    _CACHE[name] = text
    return text


def render_prompt(name: str, **values: object) -> str:
    text = load_prompt(name)
    missing: list[str] = []

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in values:
            missing.append(key)
            return match.group(0)
        value = values[key]
        return value if isinstance(value, str) else str(value)

    rendered = _PLACEHOLDER.sub(replace, text)
    if missing:
        raise PromptError(
            f"提示词 {name} 缺少占位符参数：{', '.join(sorted(set(missing)))}"
        )
    return rendered


def prompt_version() -> str:
    """提示词内容哈希，用于 evidence / metrics 缓存失效判断。"""
    digest = hashlib.sha256()
    digest.update(f"schema:{PROMPT_SCHEMA_VERSION}\n".encode())
    for path in sorted(PROMPT_DIR.glob("*.md")):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def prompt_names() -> Iterable[str]:
    return (path.stem for path in sorted(PROMPT_DIR.glob("*.md")))


def reload_prompts() -> None:
    _CACHE.clear()
