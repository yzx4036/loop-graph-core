"""插件子系统异常层级（ADR 21 §8.1）。

`PluginError` 是插件子系统根异常，挂载 `code` 与 `details` 两个诊断字段；
子类通过额外基类挂上分类标记（`ConfigFailure` / `ExecutionFailure`），
并在未显式传入 `code` 时自动填入固定默认码。

兼容承诺：`PluginError` 继承 `LoopGraphError`，调用方 `except LoopGraphError`
仍能兜住全部框架异常；已有异常的第一基类不改变。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Any

from ..errors import ConfigFailure, ExecutionFailure, LoopGraphError

#: v1 稳定错误码（ADR 21 §7.3，高 → 低优先级）。
ERROR_CODE_PRIORITY: tuple[str, ...] = (
    "USAGE",
    "PATH_ESCAPE",
    "INTEGRITY",
    "API_VERSION",
    "VALIDATION",
    "NOT_FOUND",
    "DISABLED",
    "RELOAD_FAILED",
    "SUPERSEDED",
)

#: 封闭的稳定错误码集合。
ERROR_CODES = frozenset(ERROR_CODE_PRIORITY)

_PRIORITY_INDEX = {code: index for index, code in enumerate(ERROR_CODE_PRIORITY)}


def resolve_error_code(codes: Iterable[str]) -> str:
    """按 ADR 21 §7.3 根因优先级裁决主错误码；未知码归一为 `VALIDATION`。"""
    normalized = [code if code in ERROR_CODES else "VALIDATION" for code in codes]
    if not normalized:
        return "VALIDATION"
    return min(normalized, key=lambda code: _PRIORITY_INDEX[code])


def _merge_additional(details: dict[str, Any], extra: tuple[str, ...]) -> None:
    existing = details.get("additional")
    if isinstance(existing, (list, tuple)):
        merged = tuple(str(item) for item in existing)
    elif existing is None:
        merged = ()
    else:
        merged = (str(existing),)
    details["additional"] = (*extra, *merged)


class PluginError(LoopGraphError):
    """插件子系统根异常：`code` 为稳定错误码，`details` 为结构化诊断。"""

    default_code: str | None = None

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        detail_map = dict(details) if details else {}
        raw_code = code
        normalized = raw_code if isinstance(raw_code, str) and raw_code in ERROR_CODES else "VALIDATION"
        if normalized != raw_code:
            _merge_additional(detail_map, (str(raw_code),))
        self.code: str = normalized
        self.details: Mapping[str, Any] = MappingProxyType(detail_map)
        super().__init__(message)


def _init_subclass_error(
    instance: PluginError,
    code: str | None,
    message: str | None,
    details: Mapping[str, Any] | None,
) -> None:
    """子类构造：`SubError("msg")` 自动填默认 code，`SubError("CODE", "msg")` 也可用。"""
    if message is None and instance.default_code is not None:
        message = "" if code is None else code
        code = instance.default_code
    PluginError.__init__(instance, code or "", message or "", details=details)


class PluginValidationError(PluginError, ConfigFailure):
    """声明 / manifest / 语法 / 扩展点 / 节点冲突等校验失败。"""

    default_code = "VALIDATION"

    def __init__(
        self,
        code: str | None = None,
        message: str | None = None,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        _init_subclass_error(self, code, message, details)


class PluginPathError(PluginError, ConfigFailure):
    """路径逃逸：绝对路径、反斜杠、`..`、盘符、UNC、符号链接或 entry 非 `plugin.py`。"""

    default_code = "PATH_ESCAPE"

    def __init__(
        self,
        code: str | None = None,
        message: str | None = None,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        _init_subclass_error(self, code, message, details)


class PluginNotFoundError(PluginError, ConfigFailure):
    """插件名或路径不存在。"""

    default_code = "NOT_FOUND"

    def __init__(
        self,
        code: str | None = None,
        message: str | None = None,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        _init_subclass_error(self, code, message, details)


class PluginDisabledError(PluginError, ConfigFailure):
    """插件未在 allowlist 显式启用，或已停用。"""

    default_code = "DISABLED"

    def __init__(
        self,
        code: str | None = None,
        message: str | None = None,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        _init_subclass_error(self, code, message, details)


class PluginIntegrityError(PluginError, ConfigFailure):
    """allowlist 哈希与实际内容不一致、读取期间路径漂移。"""

    default_code = "INTEGRITY"

    def __init__(
        self,
        code: str | None = None,
        message: str | None = None,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        _init_subclass_error(self, code, message, details)


class PluginReloadError(PluginError, ExecutionFailure):
    """宿主同步 / reload 失败且无法归因到更具体根因，已回滚。"""

    default_code = "RELOAD_FAILED"

    def __init__(
        self,
        code: str | None = None,
        message: str | None = None,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        _init_subclass_error(self, code, message, details)


class PluginApiVersionError(PluginError, ConfigFailure):
    """`api_version` 缺失、非字符串或非精确 `"1"`。"""

    default_code = "API_VERSION"

    def __init__(
        self,
        code: str | None = None,
        message: str | None = None,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        _init_subclass_error(self, code, message, details)


class PluginSupersededError(PluginError, ConfigFailure):
    """在途 reload 提交时 `state_version` 已变化，新代际被丢弃。"""

    default_code = "SUPERSEDED"

    def __init__(
        self,
        code: str | None = None,
        message: str | None = None,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        _init_subclass_error(self, code, message, details)


__all__ = [
    "ERROR_CODES",
    "ERROR_CODE_PRIORITY",
    "PluginApiVersionError",
    "PluginDisabledError",
    "PluginError",
    "PluginIntegrityError",
    "PluginNotFoundError",
    "PluginPathError",
    "PluginReloadError",
    "PluginSupersededError",
    "PluginValidationError",
    "resolve_error_code",
]
