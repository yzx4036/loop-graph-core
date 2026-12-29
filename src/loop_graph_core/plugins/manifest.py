"""插件声明、静态元数据、pinned 读取与动态代际构建（ADR 21 §4 / §5 / §11）。

分层纪律：

- 静态层（`read_pinned_plugin` + `analyze_plugin`）只读磁盘原始字节与 AST /
  manifest，不执行插件代码，用于 `inspect` / 发现 / 状态；
- 动态层（`execute_plugin`）从同一份 pinned bytes `compile` + `exec`，
  是 `validate` / `enable` / 宿主加载的显式授权动作；
- 路径规则、哈希算法与 manifest 校验全部按 ADR 21 §5.3 实现；
- 模块级只读声明对象（`PluginInfo` / `PluginStatus` / `PluginGeneration` 等）
  均为 `frozen=True` dataclass，字段名与 JSON 字段一致。
"""

from __future__ import annotations

import ast
import hashlib
import os
import re
import sys
import types
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PureWindowsPath
from types import MappingProxyType, ModuleType
from typing import Any

from ..clock import SystemClock
from ..graph.dag import NodeFactory
from ..observability import safe_log
from ..redact import redact_secrets
from .errors import (
    PluginApiVersionError,
    PluginError,
    PluginIntegrityError,
    PluginNotFoundError,
    PluginPathError,
    PluginReloadError,
    PluginValidationError,
    resolve_error_code,
)

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 走 dev extra 的 tomli
    import tomli as tomllib

#: v1 支持的插件 API 版本（精确字符串匹配）。
SUPPORTED_API_VERSION = "1"
#: v1 唯一扩展点。
SUPPORTED_EXTENSION_POINTS: tuple[str, ...] = ("node_factory",)
#: v1 唯一允许的入口文件名。
ENTRY_FILE = "plugin.py"
#: v1 唯一可选 manifest 文件名。
MANIFEST_FILE = "plugin.toml"
#: 声明式 manifest 文件名（目录内必须有且只有一个声明式 manifest）。
DECLARATIVE_MANIFEST_YAML = "plugin.yaml"
DECLARATIVE_MANIFEST_JSON = "plugin.json"
DECLARATIVE_MANIFEST_FILES: tuple[str, ...] = (
    DECLARATIVE_MANIFEST_YAML,
    DECLARATIVE_MANIFEST_JSON,
)
#: 一个插件目录内允许的入口标记集合（目录内最多出现一个）。
ENTRY_MARKERS: tuple[str, ...] = (ENTRY_FILE, *DECLARATIVE_MANIFEST_FILES)

#: manifest 允许字段（`sha256` 明确禁止，单独拒绝）。
_MANIFEST_KEYS = frozenset(
    {"name", "version", "api_version", "entry", "extension_points", "permissions"}
)

#: 函数上的装饰器标记属性：按注册顺序记录 `@plugin_node(...)` 的名字。
_NODE_MARKER_ATTR = "__loop_graph_plugin_node_types__"

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_SAFE_MODULE_RE = re.compile(r"[^A-Za-z0-9_]")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

#: 错误消息里的摘要上限（脱敏后截断）。
_MESSAGE_LIMIT = 240

_SYSTEM_CLOCK = SystemClock()


def _utc_now() -> str:
    """UTC ISO-8601 时间戳（秒级，含 Z；只经 SystemClock 取时）。"""
    return _SYSTEM_CLOCK.now().strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_message(exc: BaseException) -> str:
    """诊断用安全消息：脱敏并限制长度。"""
    return redact_secrets(str(exc), limit=_MESSAGE_LIMIT)


# --- 公共声明与冻结面 ---------------------------------------------------------


def plugin_node(type_name: str) -> Callable[[NodeFactory], NodeFactory]:
    """标记节点工厂函数并登记节点类型名；返回原函数。

    收集发生在 `Plugin(...)` 构造时：从调用方模块 globals（以及当前局部帧，
    覆盖测试里函数内声明的场景）扫描带标记的函数。
    """
    if not isinstance(type_name, str) or not type_name:
        raise PluginValidationError(f"节点类型名必须是非空字符串：{type_name!r}")

    def decorate(factory: NodeFactory) -> NodeFactory:
        if not callable(factory):
            raise PluginValidationError(f"节点工厂必须可调用：{factory!r}")
        existing = getattr(factory, _NODE_MARKER_ATTR, ())
        try:
            setattr(factory, _NODE_MARKER_ATTR, (*existing, type_name))
        except (AttributeError, TypeError) as exc:
            raise PluginValidationError(f"无法标记节点工厂（必须支持属性写入）：{factory!r}") from exc
        return factory

    return decorate


def _collect_decorated_nodes(frame: types.FrameType) -> dict[str, NodeFactory]:
    """从调用方模块 globals（含局部帧）收集 `@plugin_node` 标记的函数。"""
    collected: dict[str, NodeFactory] = {}
    seen_objects: set[int] = set()
    namespaces: list[Mapping[str, Any]] = [frame.f_globals]
    if frame.f_locals is not frame.f_globals:
        namespaces.append(frame.f_locals)
    for namespace in namespaces:
        for value in list(namespace.values()):
            marker = getattr(value, _NODE_MARKER_ATTR, None)
            if not marker or not callable(value):
                continue
            if id(value) in seen_objects:
                continue
            seen_objects.add(id(value))
            for node_type in marker:
                if node_type in collected:
                    raise PluginValidationError(f"节点类型名重复声明：{node_type!r}")
                collected[node_type] = value
    return collected


def _normalize_permissions(value: Any, *, source: str) -> tuple[str, ...]:
    """校验权限声明为字符串序列（只作元数据回显，不实施权限模型）。"""
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise PluginValidationError(f"{source} 必须是字符串序列：{value!r}")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise PluginValidationError(f"{source} 元素必须是非空字符串：{item!r}")
        items.append(item)
    return tuple(items)


class Plugin:
    """插件声明对象：只读属性 `name` / `version` / `api_version` / `permissions` / `nodes`。"""

    __slots__ = ("_api_version", "_name", "_nodes", "_permissions", "_version")

    _api_version: str
    _name: str
    _nodes: Mapping[str, NodeFactory]
    _permissions: tuple[str, ...]
    _version: str

    def __init__(
        self,
        name: str,
        version: str,
        *,
        api_version: str = "1",
        nodes: Mapping[str, NodeFactory] | None = None,
        permissions: Sequence[str] = (),
    ) -> None:
        if not isinstance(name, str) or not name:
            raise PluginValidationError(f"插件 name 必须是非空字符串：{name!r}")
        if not isinstance(version, str) or not version:
            raise PluginValidationError(f"插件 version 必须是非空字符串：{version!r}")
        if not isinstance(api_version, str) or api_version != SUPPORTED_API_VERSION:
            raise PluginApiVersionError(f'plugin api_version 必须精确为字符串 "{SUPPORTED_API_VERSION}"：{api_version!r}')
        declared_permissions = _normalize_permissions(permissions, source="Plugin permissions")

        frame = sys._getframe(1)
        decorated = _collect_decorated_nodes(frame)

        declared: dict[str, NodeFactory] = {}
        if nodes is not None:
            if not isinstance(nodes, Mapping):
                raise PluginValidationError(f"Plugin nodes 必须是映射：{type(nodes).__name__}")
            for node_type, factory in nodes.items():
                if not isinstance(node_type, str) or not node_type:
                    raise PluginValidationError(f"节点类型名必须是非空字符串：{node_type!r}")
                if node_type in decorated:
                    raise PluginValidationError(f"节点类型同时由装饰器与 nodes= 声明：{node_type!r}")
                if not callable(factory):
                    raise PluginValidationError(f"节点工厂必须可调用：{node_type!r}")
                if node_type in declared:
                    raise PluginValidationError(f"节点类型名重复声明：{node_type!r}")
                declared[node_type] = factory

        merged = dict(decorated)
        merged.update(declared)
        for node_type, factory in merged.items():
            if not isinstance(node_type, str) or not node_type:
                raise PluginValidationError(f"节点类型名必须是非空字符串：{node_type!r}")
            if not callable(factory):
                raise PluginValidationError(f"节点工厂必须可调用：{node_type!r}")

        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_version", version)
        object.__setattr__(self, "_api_version", api_version)
        object.__setattr__(self, "_nodes", MappingProxyType(merged))
        object.__setattr__(self, "_permissions", declared_permissions)

    @property
    def name(self) -> str:
        return self._name

    @property
    def version(self) -> str:
        return self._version

    @property
    def api_version(self) -> str:
        return self._api_version

    @property
    def permissions(self) -> tuple[str, ...]:
        return self._permissions

    @property
    def nodes(self) -> Mapping[str, NodeFactory]:
        return self._nodes

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("Plugin 是只读声明对象")

    def __repr__(self) -> str:
        return (
            f"Plugin(name={self._name!r}, version={self._version!r}, "
            f"api_version={self._api_version!r}, nodes={sorted(self._nodes)!r})"
        )


@dataclass(frozen=True)
class PluginGeneration:
    """一次加载产生的不可变代际：唯一模块名 + 独立 globals + 只读工厂视图。"""

    version: str
    sha256: str
    module: ModuleType
    factories: Mapping[str, NodeFactory]
    loaded_at: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "factories", MappingProxyType(dict(self.factories)))


@dataclass(frozen=True)
class PluginInfo:
    """插件静态/动态元数据（`dynamic_validated=False` 表示未执行插件代码）。"""

    name: str
    version: str
    api_version: str
    entry: str = ENTRY_FILE
    extension_points: tuple[str, ...] = SUPPORTED_EXTENSION_POINTS
    node_names: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    dynamic_validated: bool = False
    format: str = "python"


@dataclass(frozen=True)
class PluginStatus:
    """插件运行时状态（生命周期状态机 + 活动代际信息）。"""

    name: str
    state: str
    enabled: bool
    path: str | None = None
    sha256: str | None = None
    version: str | None = None
    state_version: int = 0
    active_sha256: str | None = None
    loaded_at: str | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None
    updated_at: str | None = None


@dataclass(frozen=True)
class SyncFailure:
    """单个插件同步失败（不终止 watch）。"""

    plugin: str
    code: str
    message: str


@dataclass(frozen=True)
class SyncResult:
    """一次 `sync_from_disk()` 的结果汇总。"""

    applied: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    failures: tuple[SyncFailure, ...] = ()


@dataclass(frozen=True)
class WatchEvent:
    """宿主 `watch()` 事件（字段名与 JSON 输出一致，空值省略）。"""

    event: str
    ts: str
    seq: int
    source: str
    ok: bool | None = None
    plugin: str | None = None
    state: str | None = None
    sha256: str | None = None
    state_version: int | None = None
    changed: tuple[str, ...] | None = None
    code: str | None = None
    message: str | None = None
    reason: str | None = None
    count: int | None = None
    duration: float | None = None
    details: Mapping[str, Any] | None = None


# --- 内部结构 ----------------------------------------------------------------


@dataclass(frozen=True)
class _ManifestData:
    name: str | None = None
    version: str | None = None
    api_version: str | None = None
    entry: str = ENTRY_FILE
    extension_points: tuple[str, ...] = SUPPORTED_EXTENSION_POINTS
    permissions: tuple[str, ...] | None = None


@dataclass(frozen=True)
class _StaticData:
    name: str | None
    version: str | None
    api_version: str
    node_names: tuple[str, ...]
    name_known: bool
    version_known: bool
    api_version_known: bool
    permissions: tuple[str, ...] = ()
    permissions_known: bool = False


@dataclass(frozen=True)
class PinnedPlugin:
    """一次性读取并固定下来的插件原始字节与哈希（`manifest=None` 表示尚未解析）。

    `format` 标识插件格式（`"python"` / `"declarative"`）；`files` 是参与哈希的
    全部声明文件原始字节（相对路径 -> bytes），声明式插件用它承载 manifest 与
    被引用的模板文件；`entry_file` 是 manifest/入口的相对路径。
    """

    root: Path
    entry_bytes: bytes
    manifest_bytes: bytes | None
    sha256: str
    manifest: _ManifestData | None = None
    format: str = "python"
    files: Mapping[str, bytes] = field(default_factory=dict)
    entry_file: str = ENTRY_FILE


_PinnedRaw = PinnedPlugin


@dataclass(frozen=True)
class _PinnedPlugin:
    raw: _PinnedRaw
    static: _StaticData


@dataclass(frozen=True)
class _PathState:
    root: Path
    entry_path: Path
    manifest_path: Path
    manifest_exists: bool
    signature: tuple[Any, ...]


# --- 路径校验 ----------------------------------------------------------------


def _is_link(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return False
    is_junction = getattr(path, "is_junction", None)
    if is_junction is not None:
        try:
            if is_junction():
                return True
        except OSError:
            return False
    return False


def _assert_no_symlink_chain(path: Path) -> None:
    """逐段检查绝对路径组件，任何符号链接 / 联接点组件即 `PATH_ESCAPE`。"""
    try:
        absolute = Path(os.path.abspath(str(path)))
    except (OSError, ValueError) as exc:
        raise PluginPathError(f"插件路径非法：{path!r}（{exc}）") from exc
    parts = absolute.parts
    if not parts:
        return
    current = Path(parts[0])
    if _is_link(current):
        raise PluginPathError(f"插件路径不得含符号链接组件：{current}")
    for part in parts[1:]:
        current = current / part
        if _is_link(current):
            raise PluginPathError(f"插件路径不得含符号链接组件：{current}")


def _dir_entry_markers(root: Path) -> list[str]:
    """返回目录内存在的入口标记（`plugin.py` / `plugin.yaml` / `plugin.json`）。"""
    return [
        name
        for name in ENTRY_MARKERS
        if (root / name).exists() or _is_link(root / name)
    ]


def _unique_entry_marker(root: Path) -> str | None:
    """目录唯一入口标记；多标记冲突 `VALIDATION` 失败关闭；无标记返回 None。"""
    markers = _dir_entry_markers(root)
    if len(markers) > 1:
        raise PluginValidationError(
            f"插件目录同时包含多种格式入口：{markers}（只允许一种格式）"
        )
    return markers[0] if markers else None


def _validate_relative_entry(value: str) -> str:
    """校验插件根内相对路径（仅用于 manifest `entry` 与固定文件名）。"""
    if not isinstance(value, str) or not value:
        raise PluginPathError(f"插件相对路径必须是非空字符串：{value!r}")
    if "\x00" in value:
        raise PluginPathError("插件相对路径不得含 NUL")
    if "\\" in value:
        raise PluginPathError(f"插件相对路径不得含反斜杠：{value!r}")
    if value.startswith("/") or _WINDOWS_DRIVE_RE.match(value) or PureWindowsPath(value).is_absolute():
        raise PluginPathError(f"插件相对路径不得是绝对路径 / 盘符 / UNC：{value!r}")
    for segment in value.split("/"):
        if segment in ("", ".", ".."):
            raise PluginPathError(f"插件相对路径含非法段：{value!r}")
        if ":" in segment:
            raise PluginPathError(f"插件相对路径不得含盘符或冒号：{value!r}")
    return value


def _resolve_root_paths(path: str | Path) -> tuple[Path, Path]:
    """解析插件根与入口路径（预检阶段）：`(resolved_root, entry_path)`。"""
    if not isinstance(path, (str, os.PathLike)):
        raise PluginPathError(f"插件路径类型非法：{type(path).__name__}")
    try:
        raw_text = os.fspath(path)
    except TypeError as exc:
        raise PluginPathError(f"插件路径非法：{path!r}（{exc}）") from exc
    if isinstance(raw_text, bytes) or "\x00" in raw_text:
        raise PluginPathError("插件路径不得为 bytes 或含 NUL")
    if not raw_text.strip():
        raise PluginPathError("插件路径不得为空")
    try:
        raw = Path(path)
    except (TypeError, ValueError, OSError) as exc:
        raise PluginPathError(f"插件路径非法：{path!r}（{exc}）") from exc
    _assert_no_symlink_chain(raw)
    if _is_link(raw):
        raise PluginPathError(f"插件根不得是符号链接：{raw}")
    try:
        exists = raw.exists()
    except (OSError, ValueError) as exc:
        raise PluginPathError(f"插件路径非法：{path!r}（{exc}）") from exc
    if not exists:
        raise PluginNotFoundError(f"插件路径不存在：{raw}")
    if raw.is_dir():
        root = raw
        marker = _unique_entry_marker(root)
        entry_path = root / ENTRY_FILE
        if marker != ENTRY_FILE:
            if _is_link(entry_path):
                raise PluginPathError(f"插件入口不得是符号链接：{entry_path}")
            raise PluginNotFoundError(f"插件入口不存在：{entry_path}")
        if _is_link(entry_path):
            raise PluginPathError(f"插件入口不得是符号链接：{entry_path}")
        if not entry_path.exists():
            raise PluginNotFoundError(f"插件入口不存在：{entry_path}")
        if not entry_path.is_file():
            raise PluginPathError(f"插件入口必须是普通文件：{entry_path}")
    elif raw.is_file():
        if raw.name != ENTRY_FILE:
            raise PluginPathError(f"v1 只允许单入口 {ENTRY_FILE}，实际：{raw.name!r}")
        root = raw.parent
        marker = _unique_entry_marker(root)
        if marker != ENTRY_FILE:
            raise PluginValidationError(
                f"插件入口文件 {raw.name!r} 不是目录内唯一入口标记：{marker!r}"
            )
        entry_path = raw
    else:
        raise PluginPathError(f"插件路径必须是目录或 {ENTRY_FILE} 文件：{raw}")

    if _is_link(root):
        raise PluginPathError(f"插件根不得是符号链接：{root}")
    try:
        root_resolved = root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise PluginPathError(f"插件根无法解析：{root}（{exc}）") from exc
    if not root_resolved.is_dir():
        raise PluginPathError(f"插件根必须是目录：{root_resolved}")
    entry_resolved = root_resolved / ENTRY_FILE
    if not entry_resolved.is_file():
        raise PluginNotFoundError(f"插件入口不存在：{entry_resolved}")
    return root_resolved, entry_resolved


def _path_signature(root: Path, entry_path: Path, manifest_path: Path) -> tuple[Any, ...]:
    """当前路径状态指纹：根 dir 的 inode + 入口/manifest 的 lstat 字段与 realpath。"""
    try:
        root_stat = os.lstat(root)
        entry_stat = os.lstat(entry_path)
    except OSError as exc:
        raise PluginIntegrityError(f"插件路径读取期间不可访问：{exc}") from exc
    manifest_stat: tuple[Any, ...] | None = None
    if manifest_path.exists() or _is_link(manifest_path):
        try:
            st = os.lstat(manifest_path)
        except OSError as exc:
            raise PluginIntegrityError(f"插件 manifest 读取期间不可访问：{exc}") from exc
        manifest_stat = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_mode)
    try:
        entry_real = str(entry_path.resolve(strict=True))
    except (OSError, RuntimeError) as exc:
        raise PluginIntegrityError(f"插件入口解析失败：{exc}") from exc
    return (
        (root_stat.st_dev, root_stat.st_ino),
        (entry_stat.st_dev, entry_stat.st_ino, entry_stat.st_size, entry_stat.st_mtime_ns, entry_stat.st_mode),
        manifest_stat,
        entry_real,
    )


def _check_manifest_and_entry(root: Path, phase: str) -> _PathState:
    """校验根内固定文件名路径（入口 `plugin.py` + 可选 `plugin.toml`）。"""
    entry_path = root / ENTRY_FILE
    manifest_path = root / MANIFEST_FILE
    for rel, candidate in ((ENTRY_FILE, entry_path), (MANIFEST_FILE, manifest_path)):
        _validate_relative_entry(rel)
        if _is_link(candidate):
            raise PluginPathError(f"插件文件不得是符号链接：{candidate}")
    if not entry_path.is_file():
        if phase == "post":
            raise PluginIntegrityError(f"插件入口在读取期间消失：{entry_path}")
        raise PluginNotFoundError(f"插件入口不存在：{entry_path}")
    try:
        entry_real = entry_path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise PluginIntegrityError(f"插件入口无法解析：{exc}") from exc
    if entry_real.parent != root or not entry_real.is_relative_to(root):
        raise PluginIntegrityError(f"插件入口逃出插件根：{entry_path} -> {entry_real}")

    manifest_exists = manifest_path.exists() or _is_link(manifest_path)
    if manifest_exists:
        if _is_link(manifest_path):
            raise PluginPathError(f"插件 manifest 不得是符号链接：{manifest_path}")
        if not manifest_path.is_file():
            raise PluginPathError(f"插件 manifest 必须是普通文件：{manifest_path}")
        try:
            manifest_real = manifest_path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise PluginIntegrityError(f"插件 manifest 无法解析：{exc}") from exc
        if manifest_real.parent != root or not manifest_real.is_relative_to(root):
            raise PluginIntegrityError(f"插件 manifest 逃出插件根：{manifest_path} -> {manifest_real}")

    signature = _path_signature(root, entry_path, manifest_path)
    return _PathState(
        root=root,
        entry_path=entry_path,
        manifest_path=manifest_path,
        manifest_exists=manifest_exists,
        signature=signature,
    )


# --- 哈希 --------------------------------------------------------------------


def compute_plugin_sha256(files: Mapping[str, bytes]) -> str:
    """ADR 21 §5.3 内容哈希：按 UTF-8 相对路径字典序编码后取 SHA-256 小写十六进制。

    每个文件编码为 `u32be(len(path_utf8)) || path_utf8 || u64be(len(content)) || content`。
    """
    digest = hashlib.sha256()
    for rel_path in sorted(files, key=lambda item: item.encode("utf-8")):
        path_bytes = rel_path.encode("utf-8")
        content = files[rel_path]
        digest.update(len(path_bytes).to_bytes(4, "big"))
        digest.update(path_bytes)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


# --- pinned 读取 -------------------------------------------------------------


def _read_python_pinned_raw(path: str | Path) -> PinnedPlugin:
    """读取 Python 插件原始字节（前后各做一次路径检查）并计算哈希，不解析 manifest。"""
    root, _entry_path = _resolve_root_paths(path)
    # 预检：根内固定文件名、符号链接、realpath 收敛。
    try:
        pre = _check_manifest_and_entry(root, "pre")
    except PluginIntegrityError as exc:
        raise PluginPathError(str(exc)) from exc

    try:
        entry_bytes = pre.entry_path.read_bytes()
    except FileNotFoundError as exc:
        raise PluginIntegrityError(f"读取插件入口时路径漂移：{pre.entry_path}") from exc
    except OSError as exc:
        raise PluginIntegrityError(f"读取插件入口失败：{pre.entry_path}（{exc}）") from exc
    manifest_bytes: bytes | None = None
    if pre.manifest_exists:
        try:
            manifest_bytes = pre.manifest_path.read_bytes()
        except FileNotFoundError as exc:
            raise PluginIntegrityError(f"读取插件 manifest 时路径漂移：{pre.manifest_path}") from exc
        except OSError as exc:
            raise PluginIntegrityError(f"读取插件 manifest 失败：{pre.manifest_path}（{exc}）") from exc

    # 后检：重新解析路径 + 固定文件检查，任何路径 / 元数据 / 存在性漂移 -> INTEGRITY 失败关闭。
    try:
        post_root, _post_entry = _resolve_root_paths(path)
        post = _check_manifest_and_entry(post_root, "post")
    except (PluginPathError, PluginNotFoundError, PluginIntegrityError) as exc:
        raise PluginIntegrityError(f"读取期间插件路径漂移：{exc}") from exc
    if post_root != root or post.signature != pre.signature or post.manifest_exists != pre.manifest_exists:
        raise PluginIntegrityError("读取期间插件路径或元数据发生漂移（失败关闭）")

    files: dict[str, bytes] = {ENTRY_FILE: entry_bytes}
    if manifest_bytes is not None:
        files[MANIFEST_FILE] = manifest_bytes
    sha256 = compute_plugin_sha256(files)
    return PinnedPlugin(
        root=root,
        entry_bytes=entry_bytes,
        manifest_bytes=manifest_bytes,
        sha256=sha256,
        manifest=None,
        format="python",
        files=MappingProxyType(files),
        entry_file=ENTRY_FILE,
    )


def read_pinned_raw(path: str | Path) -> PinnedPlugin:
    """按格式检测分派读取插件原始字节与哈希（Python / 声明式，均不执行插件代码）。"""
    from .loader import detect_loader

    loader = detect_loader(path)
    return loader.read_pinned(path)


def check_expected_sha256(actual_sha256: str, expected_sha256: str | None) -> None:
    """校验 pinned 哈希与 allowlist 权威哈希一致；不一致即 `INTEGRITY` 失败关闭。"""
    if expected_sha256 is not None and actual_sha256 != expected_sha256:
        raise PluginIntegrityError(
            "插件内容哈希与 allowlist 记录不一致（需显式 refresh 重新固化）",
            details={
                "expected_sha256": expected_sha256,
                "actual_sha256": actual_sha256,
            },
        )


def parse_pinned_manifest(pinned: PinnedPlugin) -> PinnedPlugin:
    """基于同一份 pinned bytes 解析并固化 manifest（不重读路径、不执行代码）。"""
    if pinned.manifest is not None:
        return pinned
    return replace(pinned, manifest=_parse_manifest(pinned.manifest_bytes))


def read_pinned_plugin(path: str | Path) -> PinnedPlugin:
    """读取插件原始字节并解析静态声明（Python 解析 manifest；声明式已含结构解析）。"""
    from .loader import detect_loader

    loader = detect_loader(path)
    return loader.read_pinned_parsed(path)


def _parse_manifest(manifest_bytes: bytes | None) -> _ManifestData:
    if manifest_bytes is None:
        return _ManifestData()
    try:
        text = manifest_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PluginValidationError(f"plugin.toml 不是合法 UTF-8：{exc}") from exc
    try:
        data = tomllib.loads(text)
    except Exception as exc:  # tomllib.TOMLDecodeError（3.10 tomli 同类）
        raise PluginValidationError(f"plugin.toml 解析失败：{_safe_message(exc)}") from exc
    if not isinstance(data, dict):
        raise PluginValidationError("plugin.toml 顶层必须是表（table）")

    issues: list[tuple[str, str]] = []
    if "sha256" in data:
        issues.append(
            ("VALIDATION", "plugin.toml 不允许出现 sha256 字段（权威哈希只在 allowlist）")
        )

    unknown = sorted(set(data) - _MANIFEST_KEYS - {"sha256"})
    if unknown:
        warnings.warn(
            f"plugin.toml 含未知字段（已忽略）：{unknown}",
            UserWarning,
            stacklevel=3,
        )
        safe_log("warning", "plugin.manifest_unknown_fields", fields=unknown)

    name = data.get("name")
    if name is not None and (not isinstance(name, str) or not name):
        issues.append(("VALIDATION", f"manifest name 必须是非空字符串：{name!r}"))
        name = None
    version = data.get("version")
    if version is not None and (not isinstance(version, str) or not version):
        issues.append(("VALIDATION", f"manifest version 必须是非空字符串：{version!r}"))
        version = None

    api_version = data.get("api_version")
    if api_version is not None and (
        not isinstance(api_version, str) or api_version != SUPPORTED_API_VERSION
    ):
        issues.append(
            (
                "API_VERSION",
                f'manifest api_version 必须精确为字符串 "{SUPPORTED_API_VERSION}"：{api_version!r}',
            )
        )
        api_version = None

    entry_value = data.get("entry", ENTRY_FILE)
    if not isinstance(entry_value, str):
        issues.append(("VALIDATION", f"manifest entry 必须是字符串：{entry_value!r}"))
        entry_valid = False
    else:
        entry_valid = True
        try:
            _validate_relative_entry(entry_value)
        except PluginPathError as exc:
            issues.append(("PATH_ESCAPE", str(exc)))
            entry_valid = False
    if entry_valid and entry_value != ENTRY_FILE:
        issues.append(
            ("PATH_ESCAPE", f"v1 只允许单入口 {ENTRY_FILE}，manifest entry={entry_value!r}")
        )

    extension_points = SUPPORTED_EXTENSION_POINTS
    if "extension_points" in data:
        raw_points = data["extension_points"]
        if not isinstance(raw_points, (list, tuple)) or not all(
            isinstance(point, str) and point for point in raw_points
        ):
            issues.append(
                ("VALIDATION", f"manifest extension_points 必须是字符串列表：{raw_points!r}")
            )
        else:
            supported = True
            for point in raw_points:
                if point not in SUPPORTED_EXTENSION_POINTS:
                    supported = False
                    issues.append(("VALIDATION", f"不支持的扩展点：{point!r}"))
            if supported:
                extension_points = tuple(raw_points)

    permissions: tuple[str, ...] | None = None
    if "permissions" in data:
        raw_permissions = data["permissions"]
        if not isinstance(raw_permissions, (list, tuple)) or not all(
            isinstance(item, str) and item for item in raw_permissions
        ):
            issues.append(
                ("VALIDATION", f"manifest permissions 必须是字符串列表：{raw_permissions!r}")
            )
        else:
            permissions = tuple(raw_permissions)

    if issues:
        codes = [code for code, _ in issues]
        primary = resolve_error_code(codes)
        primary_message = next(message for code, message in issues if code == primary)
        additional = tuple(dict.fromkeys(code for code in codes if code != primary))
        details: dict[str, Any] | None = (
            {"additional": additional} if additional else None
        )
        if primary == "PATH_ESCAPE":
            raise PluginPathError(primary_message, details=details)
        if primary == "API_VERSION":
            raise PluginApiVersionError(primary_message, details=details)
        raise PluginValidationError(primary_message, details=details)

    return _ManifestData(
        name=name,
        version=version,
        api_version=api_version,
        entry=entry_value if isinstance(entry_value, str) else ENTRY_FILE,
        extension_points=extension_points,
        permissions=permissions,
    )


def _manifest_of(pinned: PinnedPlugin) -> _ManifestData:
    """取得 pinned 的 manifest 数据；尚未解析时只基于 `manifest_bytes` 静态解析。"""
    if pinned.manifest is not None:
        return pinned.manifest
    return _parse_manifest(pinned.manifest_bytes)


# --- 静态分析 ----------------------------------------------------------------


def _module_root_name_imported(module_name: str, root: Path) -> bool:
    top = module_name.split(".", 1)[0]
    if not top:
        return False
    return (root / f"{top}.py").exists() or (root / top).exists()


def _reject_local_imports(tree: ast.Module, root: Path) -> None:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _module_root_name_imported(alias.name, root):
                    raise PluginValidationError(
                        f"v1 不支持目录内辅助模块导入：{alias.name!r}（插件必须自包含在 plugin.py）"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                raise PluginValidationError("v1 不支持相对导入（插件必须自包含在 plugin.py）")
            if node.module and _module_root_name_imported(node.module, root):
                raise PluginValidationError(
                    f"v1 不支持目录内辅助模块导入：{node.module!r}（插件必须自包含在 plugin.py）"
                )


def _module_constants(tree: ast.Module) -> dict[str, Any]:
    """收集模块级简单字面量常量（供 static 解析 `Plugin(name=NAME, ...)`）。"""
    env: dict[str, Any] = {}
    for stmt in tree.body:
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            targets = [stmt.targets[0]]
            value = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
            value = stmt.value
        if value is None or len(targets) != 1 or not isinstance(targets[0], ast.Name):
            continue
        try:
            env[targets[0].id] = ast.literal_eval(value)
        except (ValueError, TypeError, SyntaxError):
            continue
    return env


_UNRESOLVED = object()


def _resolve_literal(node: ast.expr | None, env: Mapping[str, Any]) -> Any:
    if node is None:
        return _UNRESOLVED
    if isinstance(node, ast.Name) and node.id in env:
        return env[node.id]
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError):
        return _UNRESOLVED


def _is_plugin_call(node: ast.expr) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name) and func.id == "Plugin":
        return True
    return isinstance(func, ast.Attribute) and func.attr == "Plugin"


def _find_plugin_assignment(tree: ast.Module) -> ast.expr:
    values: list[ast.expr] = []
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "PLUGIN":
                    values.append(stmt.value)
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "PLUGIN"
            and stmt.value is not None
        ):
            values.append(stmt.value)
    if not values:
        raise PluginValidationError("插件模块必须定义一个模块级 PLUGIN = Plugin(...)")
    if len(values) > 1:
        raise PluginValidationError("插件模块必须有且只有一个模块级 PLUGIN 赋值")
    value = values[0]
    if not _is_plugin_call(value):
        raise PluginValidationError("模块级 PLUGIN 必须是 Plugin(...) 实例")
    return value


def _extract_decorated_node_names(tree: ast.Module, env: Mapping[str, Any]) -> list[str]:
    names: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            func = decorator.func
            is_marker = (isinstance(func, ast.Name) and func.id == "plugin_node") or (
                isinstance(func, ast.Attribute) and func.attr == "plugin_node"
            )
            if not is_marker:
                continue
            arg_node: ast.expr | None = decorator.args[0] if decorator.args else None
            if arg_node is None:
                for keyword in decorator.keywords:
                    if keyword.arg == "type_name":
                        arg_node = keyword.value
                        break
            value = _resolve_literal(arg_node, env)
            if not isinstance(value, str) or not value:
                raise PluginValidationError("plugin_node 装饰器必须带非空字符串节点类型名")
            names.append(value)
    return names


def _extract_explicit_node_names(call: ast.Call, env: Mapping[str, Any]) -> list[str]:
    for keyword in call.keywords:
        if keyword.arg != "nodes":
            continue
        value_node = keyword.value
        if isinstance(value_node, ast.Name) and value_node.id in env:
            value = env[value_node.id]
            if isinstance(value, Mapping):
                keys = list(value)
            else:
                return []
        elif isinstance(value_node, ast.Dict):
            keys = []
            for key_node in value_node.keys:
                if key_node is None:
                    continue
                resolved = _resolve_literal(key_node, env)
                if resolved is _UNRESOLVED:
                    continue
                if not isinstance(resolved, str):
                    raise PluginValidationError(f"节点类型名必须是字符串：{resolved!r}")
                keys.append(resolved)
        else:
            return []
        for key in keys:
            if not isinstance(key, str) or not key:
                raise PluginValidationError(f"节点类型名必须是非空字符串：{key!r}")
        return [item for item in keys if isinstance(item, str)]
    return []


def _collect_node_names(tree: ast.Module, call: ast.Call, env: Mapping[str, Any]) -> tuple[str, ...]:
    decorator_names = _extract_decorated_node_names(tree, env)
    explicit_names = _extract_explicit_node_names(call, env)
    seen: set[str] = set()
    for name in decorator_names:
        if name in seen:
            raise PluginValidationError(f"节点类型名重复声明：{name!r}")
        seen.add(name)
    for name in explicit_names:
        if name in seen:
            raise PluginValidationError(f"节点类型名同时由装饰器与 nodes= 声明：{name!r}")
        seen.add(name)
    return tuple(sorted(seen))


def _extract_plugin_call_args(
    call: ast.Call, env: Mapping[str, Any]
) -> tuple[
    str | None,
    bool,
    str | None,
    bool,
    str,
    bool,
    tuple[str, ...],
    bool,
    bool,
]:
    """返回 `(name, name_known, version, version_known, api_version, api_known, permissions, permissions_known, permissions_declared)`。"""
    if any(keyword.arg is None for keyword in call.keywords):
        raise PluginValidationError("Plugin(...) 不支持 **kwargs 展开，必须显式声明关键字参数")
    keywords = {keyword.arg: keyword.value for keyword in call.keywords if keyword.arg is not None}
    if len(call.args) > 2:
        raise PluginValidationError(
            f"Plugin(...) 最多接受 name / version 两个位置参数，实际 {len(call.args)} 个"
        )
    allowed_keywords = {"name", "version", "api_version", "nodes", "permissions"}
    unknown_keywords = sorted(set(keywords) - allowed_keywords)
    if unknown_keywords:
        raise PluginValidationError(f"Plugin(...) 含未知参数：{unknown_keywords}")

    def _arg(position: int, name: str) -> ast.expr | None:
        if position < len(call.args):
            return call.args[position]
        return keywords.get(name)

    name_node = _arg(0, "name")
    version_node = _arg(1, "version")
    name_value = _resolve_literal(name_node, env)
    version_value = _resolve_literal(version_node, env)
    if name_node is None:
        raise PluginValidationError("Plugin(name, version, ...) 缺少 name 参数")
    if version_node is None:
        raise PluginValidationError("Plugin(name, version, ...) 缺少 version 参数")
    if name_value is not _UNRESOLVED and (not isinstance(name_value, str) or not name_value):
        raise PluginValidationError(f"Plugin name 必须是非空字符串：{name_value!r}")
    if version_value is not _UNRESOLVED and (not isinstance(version_value, str) or not version_value):
        raise PluginValidationError(f"Plugin version 必须是非空字符串：{version_value!r}")

    api_known = True
    if "api_version" not in keywords:
        api_str = SUPPORTED_API_VERSION
    else:
        api_value: Any = _resolve_literal(keywords["api_version"], env)
        if api_value is _UNRESOLVED:
            api_known = False
            api_str = SUPPORTED_API_VERSION
        else:
            if not isinstance(api_value, str) or api_value != SUPPORTED_API_VERSION:
                raise PluginApiVersionError(
                    f'plugin api_version 必须精确为字符串 "{SUPPORTED_API_VERSION}"：{api_value!r}'
                )
            api_str = api_value
    permissions: tuple[str, ...] = ()
    permissions_known = False
    permissions_declared = "permissions" in keywords
    if permissions_declared:
        permissions_value: Any = _resolve_literal(keywords["permissions"], env)
        if permissions_value is not _UNRESOLVED:
            permissions = _normalize_permissions(permissions_value, source="Plugin permissions")
            permissions_known = True
    name_known = name_value is not _UNRESOLVED
    version_known = version_value is not _UNRESOLVED
    name_str = name_value if isinstance(name_value, str) else None
    version_str = version_value if isinstance(version_value, str) else None
    return (
        name_str,
        name_known,
        version_str,
        version_known,
        api_str,
        api_known,
        permissions,
        permissions_known,
        permissions_declared,
    )


def analyze_plugin(pinned: PinnedPlugin) -> _PinnedPlugin:
    """对 pinned 字节做静态 AST 检查（不执行插件代码）。"""
    try:
        text = pinned.entry_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PluginValidationError(f"plugin.py 不是合法 UTF-8：{exc}") from exc
    try:
        tree = ast.parse(text, filename="<plugin>:plugin.py")
    except SyntaxError as exc:
        raise PluginValidationError(f"plugin.py 语法错误：{exc.msg}（行 {exc.lineno}）") from exc

    _reject_local_imports(tree, pinned.root)
    env = _module_constants(tree)
    call = _find_plugin_assignment(tree)
    if not isinstance(call, ast.Call):
        raise PluginValidationError("模块级 PLUGIN 必须是 Plugin(...) 实例")
    (
        name,
        name_known,
        version,
        version_known,
        api_version,
        api_known,
        permissions,
        permissions_known,
        permissions_declared,
    ) = _extract_plugin_call_args(call, env)
    node_names = _collect_node_names(tree, call, env)

    manifest = _manifest_of(pinned)
    normalized = pinned if pinned.manifest is not None else replace(pinned, manifest=manifest)
    if manifest.name is not None and name_known and name is not None and manifest.name != name:
        raise PluginValidationError(
            f"manifest name 与 PLUGIN.name 不一致：{manifest.name!r} != {name!r}"
        )
    if manifest.version is not None and version_known and version is not None and manifest.version != version:
        raise PluginValidationError(
            f"manifest version 与 PLUGIN.version 不一致：{manifest.version!r} != {version!r}"
        )
    if manifest.api_version is not None and api_known and manifest.api_version != api_version:
        raise PluginValidationError(
            f"manifest api_version 与 PLUGIN.api_version 不一致：{manifest.api_version!r} != {api_version!r}"
        )
    manifest_permissions = manifest.permissions if manifest.permissions is not None else ()
    if not permissions_declared:
        # 动态层 Plugin.permissions 默认空元组；PLUGIN 省略该参数时无法与 manifest
        # 非空声明一致，静态阶段直接拒绝（不能因静态解析为 unknown 而放行）。
        if manifest_permissions:
            raise PluginValidationError(
                "manifest permissions 非空但 PLUGIN 未显式声明 permissions："
                f"manifest={manifest_permissions!r}"
            )
    elif permissions_known and manifest_permissions != permissions:
        raise PluginValidationError(
            f"manifest permissions 与 PLUGIN.permissions 不一致：{manifest_permissions!r} != {permissions!r}"
        )

    static = _StaticData(
        name=name,
        version=version,
        api_version=api_version,
        node_names=node_names,
        name_known=name_known,
        version_known=version_known,
        api_version_known=api_known,
        permissions=permissions,
        permissions_known=permissions_known,
    )
    return _PinnedPlugin(raw=normalized, static=static)


def static_plugin_info(pinned: _PinnedPlugin) -> PluginInfo:
    """静态层 `PluginInfo`（`dynamic_validated=False`）。"""
    manifest = _manifest_of(pinned.raw)
    static = pinned.static
    name = static.name if static.name is not None else (manifest.name or "")
    version = static.version if static.version is not None else (manifest.version or "")
    api_version = manifest.api_version or static.api_version
    permissions = manifest.permissions if manifest.permissions is not None else static.permissions
    return PluginInfo(
        name=name,
        version=version,
        api_version=api_version,
        entry=ENTRY_FILE,
        extension_points=manifest.extension_points,
        node_names=static.node_names,
        permissions=permissions,
        dynamic_validated=False,
    )


def inspect_pinned(pinned: PinnedPlugin) -> PluginInfo:
    """仅基于给定 pinned bytes 做静态解析（不重读路径、不执行代码）。"""
    if pinned.format != "python":
        from .loader import loader_for_format

        return loader_for_format(pinned.format).inspect(pinned)
    return static_plugin_info(analyze_plugin(parse_pinned_manifest(pinned)))


# --- 动态执行与代际构建 -------------------------------------------------------


def sanitize_module_name(name: str) -> str:
    cleaned = _SAFE_MODULE_RE.sub("_", name) or "plugin"
    return cleaned


def execute_plugin(
    pinned: _PinnedPlugin,
    *,
    module_name: str,
    expected_name: str | None = None,
) -> tuple[PluginGeneration, Plugin]:
    """从 pinned bytes 编译执行插件顶层代码，校验声明并返回 `(代际, PLUGIN 对象)`。"""
    raw = pinned.raw
    try:
        code = compile(raw.entry_bytes, "<plugin>:plugin.py", "exec")
    except SyntaxError as exc:
        raise PluginValidationError(f"plugin.py 编译失败：{exc.msg}（行 {exc.lineno}）") from exc
    module = ModuleType(module_name)
    module.__file__ = str(raw.root / ENTRY_FILE)
    module.__package__ = ""
    try:
        exec(code, module.__dict__)  # noqa: S102 - 受信插件，显式授权动态执行（ADR 21 §5.2）
    except PluginError:
        raise
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, GeneratorExit)):
            raise
        raise PluginReloadError(
            f"插件顶层代码执行失败：{type(exc).__name__}: {_safe_message(exc)}",
            details={"stage": "import", "exception": type(exc).__name__},
        ) from exc

    plugin = module.__dict__.get("PLUGIN")
    if not isinstance(plugin, Plugin):
        raise PluginValidationError("模块级 PLUGIN 必须是 Plugin 实例")
    if not isinstance(plugin.name, str) or not plugin.name:
        raise PluginValidationError(f"插件 name 必须是非空字符串：{plugin.name!r}")
    if not isinstance(plugin.version, str) or not plugin.version:
        raise PluginValidationError(f"插件 version 必须是非空字符串：{plugin.version!r}")
    if not isinstance(plugin.api_version, str) or plugin.api_version != SUPPORTED_API_VERSION:
        raise PluginApiVersionError(
            f'plugin api_version 必须精确为字符串 "{SUPPORTED_API_VERSION}"：{plugin.api_version!r}'
        )
    if expected_name is not None and plugin.name != expected_name:
        raise PluginValidationError(
            f"插件声明 name={plugin.name!r} 与期望名字 {expected_name!r} 不一致"
        )
    manifest = _manifest_of(raw)
    if manifest.name is not None and manifest.name != plugin.name:
        raise PluginValidationError(
            f"manifest name 与 PLUGIN.name 不一致：{manifest.name!r} != {plugin.name!r}"
        )
    if manifest.version is not None and manifest.version != plugin.version:
        raise PluginValidationError(
            f"manifest version 与 PLUGIN.version 不一致：{manifest.version!r} != {plugin.version!r}"
        )
    if manifest.api_version is not None and manifest.api_version != plugin.api_version:
        raise PluginValidationError(
            f"manifest api_version 与 PLUGIN.api_version 不一致：{manifest.api_version!r} != {plugin.api_version!r}"
        )
    manifest_permissions = manifest.permissions if manifest.permissions is not None else ()
    if manifest_permissions != plugin.permissions:
        raise PluginValidationError(
            f"manifest permissions 与 PLUGIN.permissions 不一致：{manifest_permissions!r} != {plugin.permissions!r}"
        )
    for node_type, factory in plugin.nodes.items():
        if not isinstance(node_type, str) or not node_type:
            raise PluginValidationError(f"节点类型名必须是非空字符串：{node_type!r}")
        if not callable(factory):
            raise PluginValidationError(f"节点工厂必须可调用：{node_type!r}")

    generation = PluginGeneration(
        version=plugin.version,
        sha256=raw.sha256,
        module=module,
        factories=MappingProxyType(dict(plugin.nodes)),
        loaded_at=_utc_now(),
    )
    return generation, plugin


def dynamic_plugin_info(
    name: str,
    generation: PluginGeneration,
    manifest: _ManifestData,
    *,
    permissions: Sequence[str] = (),
) -> PluginInfo:
    """动态校验后的 `PluginInfo`（`dynamic_validated=True`）。"""
    effective_permissions = (
        manifest.permissions if manifest.permissions is not None else tuple(permissions)
    )
    return PluginInfo(
        name=name,
        version=generation.version,
        api_version=SUPPORTED_API_VERSION,
        entry=ENTRY_FILE,
        extension_points=manifest.extension_points,
        node_names=tuple(sorted(generation.factories)),
        permissions=effective_permissions,
        dynamic_validated=True,
    )


__all__ = [
    "DECLARATIVE_MANIFEST_FILES",
    "DECLARATIVE_MANIFEST_JSON",
    "DECLARATIVE_MANIFEST_YAML",
    "ENTRY_FILE",
    "ENTRY_MARKERS",
    "MANIFEST_FILE",
    "SUPPORTED_API_VERSION",
    "SUPPORTED_EXTENSION_POINTS",
    "PinnedPlugin",
    "Plugin",
    "PluginGeneration",
    "PluginInfo",
    "PluginStatus",
    "SyncFailure",
    "SyncResult",
    "WatchEvent",
    "compute_plugin_sha256",
    "inspect_pinned",
    "parse_pinned_manifest",
    "plugin_node",
    "read_pinned_plugin",
    "read_pinned_raw",
]
