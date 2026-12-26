"""插件系统公开 API（ADR 21 §11 冻结面）。

- 声明与装饰器：`Plugin`、`plugin_node`；
- 不可变数据模型：`PluginGeneration`、`PluginInfo`、`PluginStatus`、
  `SyncFailure`、`SyncResult`、`WatchEvent`、`NodeRegistrySnapshot`；
- 生命周期与热插拔：`PluginManager`；
- 异常层级：`PluginError` 及 8 个按错误码分类的子类。
"""

from __future__ import annotations

from ..graph.dag import NodeRegistrySnapshot
from .errors import (
    ERROR_CODE_PRIORITY,
    ERROR_CODES,
    PluginApiVersionError,
    PluginDisabledError,
    PluginError,
    PluginIntegrityError,
    PluginNotFoundError,
    PluginPathError,
    PluginReloadError,
    PluginSupersededError,
    PluginValidationError,
    resolve_error_code,
)
from .manager import PluginManager
from .manifest import (
    Plugin,
    PluginGeneration,
    PluginInfo,
    PluginStatus,
    SyncFailure,
    SyncResult,
    WatchEvent,
    plugin_node,
)

__all__ = [
    "ERROR_CODES",
    "ERROR_CODE_PRIORITY",
    "NodeRegistrySnapshot",
    "Plugin",
    "PluginApiVersionError",
    "PluginDisabledError",
    "PluginError",
    "PluginGeneration",
    "PluginInfo",
    "PluginIntegrityError",
    "PluginManager",
    "PluginNotFoundError",
    "PluginPathError",
    "PluginReloadError",
    "PluginStatus",
    "PluginSupersededError",
    "PluginValidationError",
    "SyncFailure",
    "SyncResult",
    "WatchEvent",
    "plugin_node",
    "resolve_error_code",
]
