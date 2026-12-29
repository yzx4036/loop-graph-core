"""通用插件加载抽象、格式检测与内置 loader 注册表（#78 / #77 / #76）。

设计要点：

- `PluginLoader` 协议统一 `format_id` / `can_load` / `read_pinned` / `inspect` /
  `load`，Manager 与 CLI 不再硬编码 Python `plugin.py` 特例路径；
- `PythonPluginLoader` 承载既有 `node_factory` 插件逻辑（行为与签名语义不变）；
- `DeclarativePluginLoader` 承载 YAML / JSON 声明式节点插件（不执行代码）；
- `default_loaders()` 返回 `[PythonPluginLoader(), DeclarativePluginLoader()]`；
- 所有格式的 pinned 读取都走同一套路径安全 / TOCTOU / 内容哈希纪律，声明式
  哈希覆盖 manifest 与全部被引用的模板文件原始字节。
"""

from __future__ import annotations

import itertools
import os
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Protocol, runtime_checkable

from ..graph.dag import NodeFactory
from .declarative import (
    DeclarativeSpec,
    build_declarative_factories,
    parse_declarative_manifest,
    read_pinned_declarative,
)
from .errors import (
    PluginError,
    PluginIntegrityError,
    PluginNotFoundError,
    PluginPathError,
    PluginValidationError,
)
from .manifest import (
    DECLARATIVE_MANIFEST_FILES,
    ENTRY_FILE,
    PinnedPlugin,
    PluginGeneration,
    PluginInfo,
    _assert_no_symlink_chain,
    _is_link,
    _read_python_pinned_raw,
    _unique_entry_marker,
    _utc_now,
    analyze_plugin,
    check_expected_sha256,
    dynamic_plugin_info,
    execute_plugin,
    parse_pinned_manifest,
    sanitize_module_name,
    static_plugin_info,
)

#: 内置插件格式标识（allowlist 可选的 `format` 字段使用同一口径）。
PLUGIN_FORMAT_PYTHON = "python"
PLUGIN_FORMAT_DECLARATIVE = "declarative"

_MODULE_COUNTER = itertools.count(1)
_MODULE_COUNTER_LOCK = threading.Lock()


def _next_module_number() -> int:
    with _MODULE_COUNTER_LOCK:
        return next(_MODULE_COUNTER)


@dataclass(frozen=True)
class LoadedPlugin:
    """一次动态加载的结果：静态信息 + 不可变代际 + 节点工厂。"""

    info: PluginInfo
    generation: PluginGeneration
    root: Path
    sha256: str
    version: str
    node_names: tuple[str, ...]
    format: str = PLUGIN_FORMAT_PYTHON


@runtime_checkable
class PluginLoader(Protocol):
    """插件格式 loader 协议：格式检测、静态 inspect、校验后 load。"""

    format_id: str

    def can_load(self, path: str | Path) -> bool: ...

    def read_pinned(self, path: str | Path) -> PinnedPlugin: ...

    def read_pinned_parsed(self, path: str | Path) -> PinnedPlugin: ...

    def inspect(
        self, target: PinnedPlugin | str | Path, pinned: PinnedPlugin | None = None
    ) -> PluginInfo: ...

    def load(
        self,
        pinned: PinnedPlugin,
        *,
        expected_name: str | None = None,
        expected_sha: str | None = None,
    ) -> LoadedPlugin: ...


# --- 格式检测 ----------------------------------------------------------------


def _select_inspect_pinned(
    loader: PluginLoader, target: PinnedPlugin | str | Path, pinned: PinnedPlugin | None
) -> PinnedPlugin:
    if isinstance(target, PinnedPlugin):
        return target if pinned is None else pinned
    if pinned is not None:
        return pinned
    return loader.read_pinned(target)


def _probe_builtin_format(
    path: str | Path,
) -> tuple[str | None, PluginError | None, bool, bool]:
    """探测内置格式：返回 `(format, error, allow_custom, unmarked_dir)`。

    - 目录或入口文件都执行同一套「同目录唯一入口标记」规则：
      标记 = `plugin.py` / `plugin.yaml` / `plugin.json`，多于 1 个即 `VALIDATION`；
      直接传入文件路径时，该文件必须是目录内唯一标记。
    - 无任何内置标记的目录 / 非标准文件名文件交给注册表 `can_load` 探测（allow_custom）。
    """
    if not isinstance(path, (str, os.PathLike)):
        return None, PluginPathError(f"插件路径类型非法：{type(path).__name__}"), False, False
    try:
        raw_text = os.fspath(path)
    except TypeError as exc:
        return (
            None,
            PluginPathError(f"插件路径非法：{path!r}（{exc}）"),
            False,
            False,
        )
    if isinstance(raw_text, bytes) or "\x00" in raw_text:
        return None, PluginPathError("插件路径不得为 bytes 或含 NUL"), False, False
    if not raw_text.strip():
        return None, PluginPathError("插件路径不得为空"), False, False
    try:
        raw = Path(path)
    except (TypeError, ValueError, OSError) as exc:
        return (
            None,
            PluginPathError(f"插件路径非法：{path!r}（{exc}）"),
            False,
            False,
        )
    try:
        _assert_no_symlink_chain(raw)
        if _is_link(raw):
            raise PluginPathError(f"插件根不得是符号链接：{raw}")
        exists = raw.exists()
    except PluginPathError as exc:
        return None, exc, False, False
    except (OSError, ValueError) as exc:
        return (
            None,
            PluginPathError(f"插件路径非法：{path!r}（{exc}）"),
            False,
            False,
        )
    if not exists:
        return None, PluginNotFoundError(f"插件路径不存在：{raw}"), False, False
    if raw.is_dir():
        try:
            marker = _unique_entry_marker(raw)
        except PluginError as exc:
            return None, exc, False, False
        if marker is None:
            return (
                None,
                PluginValidationError(
                    "插件目录没有可识别的插件入口标记"
                    f"（需要 {ENTRY_FILE} / {' / '.join(DECLARATIVE_MANIFEST_FILES)} 之一）：{raw}"
                ),
                True,
                True,
            )
        if marker in DECLARATIVE_MANIFEST_FILES:
            return PLUGIN_FORMAT_DECLARATIVE, None, True, False
        return PLUGIN_FORMAT_PYTHON, None, True, False
    if raw.is_file():
        if raw.name not in (ENTRY_FILE, *DECLARATIVE_MANIFEST_FILES):
            # 非标准入口文件：必须先检查父目录内置入口标记，禁止绕过唯一入口规则。
            try:
                parent_marker = _unique_entry_marker(raw.parent)
            except PluginError as exc:
                return None, exc, False, False
            if parent_marker is not None:
                return (
                    None,
                    PluginValidationError(
                        f"插件目录已包含内置格式入口 {parent_marker!r}，"
                        f"不允许以非标准入口文件 {raw.name!r} 作为自定义插件入口：{raw.parent}"
                    ),
                    False,
                    False,
                )
            return (
                None,
                PluginPathError(
                    f"插件入口只允许 {ENTRY_FILE} / {' / '.join(DECLARATIVE_MANIFEST_FILES)}，"
                    f"实际：{raw.name!r}"
                ),
                True,
                False,
            )
        try:
            marker = _unique_entry_marker(raw.parent)
        except PluginError as exc:
            return None, exc, False, False
        if marker != raw.name:
            return (
                None,
                PluginValidationError(
                    f"插件入口文件 {raw.name!r} 不是目录内唯一入口标记：{marker!r}"
                ),
                False,
                False,
            )
        if raw.name == ENTRY_FILE:
            return PLUGIN_FORMAT_PYTHON, None, True, False
        return PLUGIN_FORMAT_DECLARATIVE, None, True, False
    return (
        None,
        PluginPathError(f"插件路径必须是目录或插件入口文件：{raw}"),
        False,
        False,
    )


def detect_plugin_format(path: str | Path) -> str:
    """按路径静态标记检测插件格式：`plugin.py` -> python；`plugin.yaml/json` -> declarative。

    不读取文件内容、不执行插件代码；目录内同时存在多种格式入口、或直接入口文件
    不是目录内唯一入口标记时 `VALIDATION` 失败关闭；无内置标记的已存在目录保持
    兼容语义返回 `python`（自定义 loader 的探测由 `detect_loader` 完成）。
    """
    fmt, error, _allow_custom, unmarked_dir = _probe_builtin_format(path)
    if fmt is not None:
        return fmt
    if unmarked_dir:
        return PLUGIN_FORMAT_PYTHON
    assert error is not None
    raise error


# --- 内置 loader --------------------------------------------------------------


class PythonPluginLoader:
    """Python `node_factory` 插件 loader（承载既有 v1 行为，语义不变）。"""

    format_id = PLUGIN_FORMAT_PYTHON

    def can_load(self, path: str | Path) -> bool:
        try:
            return detect_plugin_format(path) == self.format_id
        except PluginError:
            return False

    def read_pinned(self, path: str | Path) -> PinnedPlugin:
        return _read_python_pinned_raw(path)

    def read_pinned_parsed(self, path: str | Path) -> PinnedPlugin:
        return parse_pinned_manifest(self.read_pinned(path))

    def inspect(
        self, target: PinnedPlugin | str | Path, pinned: PinnedPlugin | None = None
    ) -> PluginInfo:
        raw = _select_inspect_pinned(self, target, pinned)
        if raw.format != self.format_id:
            raise PluginValidationError(
                f"PythonPluginLoader 无法解析格式为 {raw.format!r} 的 pinned 字节"
            )
        return static_plugin_info(analyze_plugin(parse_pinned_manifest(raw)))

    def load(
        self,
        pinned: PinnedPlugin,
        *,
        expected_name: str | None = None,
        expected_sha: str | None = None,
    ) -> LoadedPlugin:
        if pinned.format != self.format_id:
            raise PluginValidationError(
                f"PythonPluginLoader 无法加载格式为 {pinned.format!r} 的 pinned 字节"
            )
        check_expected_sha256(pinned.sha256, expected_sha)
        pinned_analyzed = analyze_plugin(parse_pinned_manifest(pinned))
        static = pinned_analyzed.static
        if (
            expected_name is not None
            and static.name_known
            and static.name is not None
            and static.name != expected_name
        ):
            raise PluginValidationError(
                f"插件声明 name={static.name!r} 与期望名字 {expected_name!r} 不一致"
            )
        manifest = pinned_analyzed.raw.manifest
        if manifest is None:  # pragma: no cover - analyze_plugin 已解析并固化 manifest
            raise PluginValidationError("插件 manifest 未解析")
        module_base = expected_name or static.name or manifest.name or "plugin"
        module_name = (
            f"loop_graph_plugin_{sanitize_module_name(module_base)}_{_next_module_number()}"
        )
        generation, plugin = execute_plugin(
            pinned_analyzed, module_name=module_name, expected_name=expected_name
        )
        info = dynamic_plugin_info(
            plugin.name, generation, manifest, permissions=plugin.permissions
        )
        return LoadedPlugin(
            info=info,
            generation=generation,
            root=pinned.root,
            sha256=pinned.sha256,
            version=generation.version,
            node_names=tuple(sorted(generation.factories)),
            format=self.format_id,
        )


def _materialize_declarative(
    pinned: PinnedPlugin,
) -> tuple[DeclarativeSpec, dict[str, NodeFactory]]:
    manifest_rel = pinned.entry_file
    manifest_bytes = pinned.files.get(manifest_rel)
    if manifest_bytes is None:
        raise PluginIntegrityError(f"pinned 字节缺少声明式 manifest：{manifest_rel!r}")
    spec = parse_declarative_manifest(manifest_bytes, manifest_rel)
    factories = build_declarative_factories(spec, pinned.files)
    return spec, factories


class DeclarativePluginLoader:
    """声明式节点插件 loader（YAML / JSON + 可选模板文件，不执行代码）。"""

    format_id = PLUGIN_FORMAT_DECLARATIVE

    def can_load(self, path: str | Path) -> bool:
        try:
            return detect_plugin_format(path) == self.format_id
        except PluginError:
            return False

    def read_pinned(self, path: str | Path) -> PinnedPlugin:
        return read_pinned_declarative(path)

    def read_pinned_parsed(self, path: str | Path) -> PinnedPlugin:
        return self.read_pinned(path)

    def inspect(
        self, target: PinnedPlugin | str | Path, pinned: PinnedPlugin | None = None
    ) -> PluginInfo:
        raw = _select_inspect_pinned(self, target, pinned)
        if raw.format != self.format_id:
            raise PluginValidationError(
                f"DeclarativePluginLoader 无法解析格式为 {raw.format!r} 的 pinned 字节"
            )
        spec, _factories = _materialize_declarative(raw)
        return PluginInfo(
            name=spec.name,
            version=spec.version,
            api_version=spec.api_version,
            entry=raw.entry_file,
            extension_points=spec.extension_points,
            node_names=tuple(sorted(node.name for node in spec.nodes)),
            permissions=spec.permissions,
            dynamic_validated=False,
            format=self.format_id,
        )

    def load(
        self,
        pinned: PinnedPlugin,
        *,
        expected_name: str | None = None,
        expected_sha: str | None = None,
    ) -> LoadedPlugin:
        if pinned.format != self.format_id:
            raise PluginValidationError(
                f"DeclarativePluginLoader 无法加载格式为 {pinned.format!r} 的 pinned 字节"
            )
        check_expected_sha256(pinned.sha256, expected_sha)
        spec, factories = _materialize_declarative(pinned)
        if expected_name is not None and spec.name != expected_name:
            raise PluginValidationError(
                f"插件声明 name={spec.name!r} 与期望名字 {expected_name!r} 不一致"
            )
        module_name = (
            f"loop_graph_declarative_{sanitize_module_name(expected_name or spec.name)}"
            f"_{_next_module_number()}"
        )
        module = ModuleType(module_name)
        module.__file__ = str(pinned.root / pinned.entry_file)
        module.__package__ = ""
        generation = PluginGeneration(
            version=spec.version,
            sha256=pinned.sha256,
            module=module,
            factories=MappingProxyType(dict(factories)),
            loaded_at=_utc_now(),
        )
        node_names = tuple(sorted(factories))
        info = PluginInfo(
            name=spec.name,
            version=spec.version,
            api_version=spec.api_version,
            entry=pinned.entry_file,
            extension_points=spec.extension_points,
            node_names=node_names,
            permissions=spec.permissions,
            dynamic_validated=True,
            format=self.format_id,
        )
        return LoadedPlugin(
            info=info,
            generation=generation,
            root=pinned.root,
            sha256=pinned.sha256,
            version=spec.version,
            node_names=node_names,
            format=self.format_id,
        )


# --- loader 注册表与选择 ------------------------------------------------------


def default_loaders() -> list[PluginLoader]:
    """内置 loader 注册表（顺序：Python 节点插件 -> 声明式节点插件）。"""
    return [PythonPluginLoader(), DeclarativePluginLoader()]


def _registered(loaders: Sequence[PluginLoader] | None) -> list[PluginLoader]:
    return list(default_loaders() if loaders is None else loaders)


def loader_for_format(
    format_id: str, *, loaders: Sequence[PluginLoader] | None = None
) -> PluginLoader:
    """按格式标识取 loader；未知格式 `VALIDATION` 失败关闭。"""
    for loader in _registered(loaders):
        if loader.format_id == format_id:
            return loader
    raise PluginValidationError(f"未知插件格式：{format_id!r}")


def detect_loader(
    path: str | Path, *, loaders: Sequence[PluginLoader] | None = None
) -> PluginLoader:
    """按路径检测格式并选择对应 loader（内置标记优先，无标记目录交给自定义 loader 探测）。"""
    registered = _registered(loaders)
    fmt, fmt_error, allow_custom, unmarked_dir = _probe_builtin_format(path)
    if fmt is not None:
        for loader in registered:
            if loader.format_id == fmt:
                return loader
    if fmt_error is not None and not allow_custom:
        # 硬错误（多入口冲突 / 路径逃逸 / 不存在等）不得被自定义 loader 掩盖。
        raise fmt_error
    if unmarked_dir:
        # 内置 Python/Declarative loader 不参与无标记目录的自定义探测（避免旧兼容语义造成歧义）。
        custom_loaders = [
            loader
            for loader in registered
            if not isinstance(loader, (PythonPluginLoader, DeclarativePluginLoader))
        ]
        custom_matches: list[PluginLoader] = []
        for loader in custom_loaders:
            try:
                matched = loader.can_load(path)
            except PluginError:
                matched = False
            if matched:
                custom_matches.append(loader)
        if len(custom_matches) == 1:
            return custom_matches[0]
        if len(custom_matches) > 1:
            raise PluginValidationError(
                f"多个插件 loader 同时匹配该路径：{[loader.format_id for loader in custom_matches]}"
            )
        # 无自定义 loader 认领：若注册表含内置 Python loader 则保持旧回退语义
        #（后续 read_pinned 按旧路径语义返回 NOT_FOUND）；否则直接 NOT_FOUND。
        for loader in registered:
            if isinstance(loader, PythonPluginLoader) or loader.format_id == PLUGIN_FORMAT_PYTHON:
                return loader
        raise PluginNotFoundError(f"插件入口不存在：{Path(path) / ENTRY_FILE}")
    matches: list[PluginLoader] = []
    for loader in registered:
        try:
            matched = loader.can_load(path)
        except PluginError:
            matched = False
        if matched:
            matches.append(loader)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise PluginValidationError(
            f"多个插件 loader 同时匹配该路径：{[loader.format_id for loader in matches]}"
        )
    if fmt_error is not None:
        raise fmt_error
    raise PluginValidationError(f"无法识别插件格式：{path!r}")


__all__ = [
    "PLUGIN_FORMAT_DECLARATIVE",
    "PLUGIN_FORMAT_PYTHON",
    "DeclarativePluginLoader",
    "LoadedPlugin",
    "PluginLoader",
    "PythonPluginLoader",
    "default_loaders",
    "detect_loader",
    "detect_plugin_format",
    "loader_for_format",
]
