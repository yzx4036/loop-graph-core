"""密钥脱敏：诊断文本（异常消息 / traceback / failure.json）共享同一套规则。

`llm` 与 `session` 都可能在错误信息里带出上游原文，统一在这里处理：
Bearer token 与 `api_key=...` / `token: ...` 形式的凭据替换成 `***`，可选限长。
"""

from __future__ import annotations

import re

#: 需要脱敏的密钥形态。
SECRET_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)((?:api[_-]?key|access[_-]?key|token|secret|password)\s*[:=]\s*)[^\s,;'\"）)]+"),
)


def redact_secrets(text: str, *, limit: int | None = None) -> str:
    """把凭据替换为 `***`；`limit` 给定时截断并加省略号。"""
    for pattern in SECRET_PATTERNS:
        text = pattern.sub(lambda match: match.group(1) + "***", text)
    if limit is not None and len(text) > limit:
        text = text[:limit] + "…"
    return text
