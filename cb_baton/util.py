"""Small text helpers used to keep MCP responses compact and clean."""

from __future__ import annotations

import re

_SECRET_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)((?:access[_-]?token|refresh[_-]?token|id[_-]?token|api[_-]?key|password|secret|authorization|cookie)\s*[=:]\s*)[^\s,;\"']+"),
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def one_line(text: object, limit: int = 500) -> str:
    """Convert arbitrary text to a bounded single line with secrets redacted."""
    if text is None:
        return ""
    value = str(text)
    value = _CONTROL_RE.sub(" ", value)
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub(r"\1[redacted]", value)
    value = re.sub(r"\s+", " ", value).strip()
    if len(value) > limit:
        value = value[: max(0, limit - 1)] + "…"
    return value


def clip_middle(text: str, limit: int) -> tuple[str, bool, int]:
    """Keep head and tail of long final text; return (text, truncated, original_len)."""
    if len(text) <= limit:
        return text, False, len(text)
    if limit <= 0:
        return "", True, len(text)
    head = int(limit * 0.6)
    tail = max(0, limit - head)
    marker = f"\n…[已省略 {len(text) - head - tail} 字符]…\n"
    if len(marker) >= limit:
        clipped = text[:limit]
        return clipped, True, len(text)
    tail = limit - head - len(marker)
    clipped = text[:head] + marker + (text[-tail:] if tail > 0 else "")
    return clipped, True, len(text)
