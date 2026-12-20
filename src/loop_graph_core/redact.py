"""密钥脱敏：诊断文本（异常消息 / traceback / failure.json）共享同一套规则。

`llm`、`session` 与 `provider_login` 都可能在错误信息里带出上游原文，统一在这里
处理：Bearer token、`api_key=...` / `token: ...`（含引号与 JSON 形式）以及
独立出现的常见凭据前缀（如 `sk-...`）替换成 `***`；最后再遮蔽无法确认安全的
不透明长串（哈希 / token / base64），同时保留普通单词与数字等排障信息。可选限长。
"""

from __future__ import annotations

import re

#: 键值对里的键名（大小写不敏感）。
_KEY_NAMES = r"api[_-]?key|access[_-]?key|token|secret|password"
#: 带引号的值：配对引号 + 反斜杠转义（双引号值与单引号值分开写，值内允许另一种引号）；
#: 未闭合引号放在配对引号之后，匹配到行尾（宁可多遮，不漏）。
_QUOTED_VALUE = r'"(?:\\.|[^"\\\r\n])*"|\'(?:\\.|[^\'\\\r\n])*\'|["\'][^\r\n]*'
#: 键值对：键的引号必须配对；值可以是引号包裹、未闭合引号或裸值。
#: 键名前的定宽负向后顾排除诊断语境（`unexpected token: ...` 不是凭据）。
_KEYVALUE_RE = re.compile(
    r"(?i)(?P<prefix>"
    r"(?<!unexpected )(?<!invalid )(?<!unknown )(?<!expected )(?<!missing )"
    rf"(?P<key_quote>[\"']?)(?:{_KEY_NAMES})(?P=key_quote)\s*[:=]\s*)"
    rf"(?P<value>{_QUOTED_VALUE}|[^\s,;'\"）)]+)"
)
#: 无键名、独立出现的常见凭据前缀：主体 ≥20 且含数字（真实凭据远长于模型名）。
_PREFIX_RE = re.compile(
    r"(?i)\b(?:sk|ghp|gho|ghs|github_pat|xox[abprs])[-_](?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{20,}"
)
#: 不透明长串：≥16 个无空白字符；只有字母与数字混合（或含 base64 符号）才遮蔽。
#: 不含 '='：否则 `model=sk-testmodel123` 这类诊断会被当成一个长串整体吞掉。
_OPAQUE_RE = re.compile(r"[A-Za-z0-9+/_-]{16,}")

#: 需要脱敏的密钥形态（顺序即替换顺序）：
#: 1. Bearer token；
#: 2. 键值对（键可带引号、值可带引号：覆盖 `api_key=...`、`"token": "..."`）；
#: 3. 无键名、独立出现的常见凭据前缀（如 `sk-...`、`ghp_...`）。
SECRET_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    _KEYVALUE_RE,
    _PREFIX_RE,
)


def _mask(match: re.Match[str]) -> str:
    """遮蔽匹配到的凭据：键值对保留键与分隔符，其余整体替换。"""
    groups = match.groupdict()
    prefix = groups.get("prefix")
    if prefix is None:
        if match.groups():
            return match.group(1) + "***"
        return "***"
    return prefix + "***"


def _mask_opaque(match: re.Match[str]) -> str:
    """遮蔽不透明的长串（哈希 / token / base64），保留普通单词与纯数字。"""
    run = match.group(0)
    has_digit = any(ch.isdigit() for ch in run)
    has_alpha = any(ch.isalpha() for ch in run)
    if (has_digit and has_alpha) or any(ch in "+/" for ch in run):
        return "***"
    return run


def redact_secrets(text: str, *, limit: int | None = None) -> str:
    """把凭据替换为 `***`；`limit` 给定时截断并加省略号。"""
    for pattern in SECRET_PATTERNS:
        text = pattern.sub(_mask, text)
    text = _OPAQUE_RE.sub(_mask_opaque, text)
    if limit is not None and len(text) > limit:
        text = text[:limit] + "…"
    return text
