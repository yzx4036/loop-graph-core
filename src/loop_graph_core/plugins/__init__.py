"""插件系统公开 API（ADR 21 §11 冻结面）。

- 声明与装饰器：`Plugin`、`plugin_node`；
- 不可变数据模型：`PluginGeneration`、`PluginInfo`、`PluginStatus`、
  `SyncFailure`、`SyncResult`、`WatchEvent`、`NodeRegistrySnapshot`；
- 通用加载抽象：`PluginLoader`、`LoadedPlugin`、`PythonPluginLoader`、
  `DeclarativePluginLoader`、`default_loaders`、`detect_loader`；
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
from .loader import (
    PLUGIN_FORMAT_DECLARATIVE,
    PLUGIN_FORMAT_PYTHON,
    DeclarativePluginLoader,
    LoadedPlugin,
    PluginLoader,
    PythonPluginLoader,
    default_loaders,
    detect_loader,
    detect_plugin_format,
    loader_for_format,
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
    "PLUGIN_FORMAT_DECLARATIVE",
    "PLUGIN_FORMAT_PYTHON",
    "DeclarativePluginLoader",
    "LoadedPlugin",
    "NodeRegistrySnapshot",
    "Plugin",
    "PluginApiVersionError",
    "PluginDisabledError",
    "PluginError",
    "PluginGeneration",
    "PluginInfo",
    "PluginIntegrityError",
    "PluginLoader",
    "PluginManager",
    "PluginNotFoundError",
    "PluginPathError",
    "PluginReloadError",
    "PluginStatus",
    "PluginSupersededError",
    "PluginValidationError",
    "PythonPluginLoader",
    "SyncFailure",
    "SyncResult",
    "WatchEvent",
    "default_loaders",
    "detect_loader",
    "detect_plugin_format",
    "loader_for_format",
    "plugin_node",
    "resolve_error_code",
]
