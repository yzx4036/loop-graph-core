"""插件系统核心与热插拔测试（ADR 21 §10.2–10.5）。

覆盖：静态/动态执行时点、路径与 manifest 校验、pinned bytes TOCTOU、双声明
E2E、磁盘控制面分离、热插拔四类、并发与代际隔离、registry 快照回归。
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import subprocess
import sys
import threading
import time
import types
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from loop_graph_core.graph import (
    END,
    HAS_LANGGRAPH,
    DagError,
    DagSpec,
    GraphSpec,
    NodeRegistry,
    NodeRegistrySnapshot,
    build_graph,
    compile_graph,
)
from loop_graph_core.plugins import (
    ERROR_CODE_PRIORITY,
    Plugin,
    PluginApiVersionError,
    PluginDisabledError,
    PluginError,
    PluginIntegrityError,
    PluginManager,
    PluginNotFoundError,
    PluginPathError,
    PluginReloadError,
    PluginStatus,
    PluginSupersededError,
    PluginValidationError,
    plugin_node,
    resolve_error_code,
)
from loop_graph_core.plugins.manifest import (
    inspect_pinned,
    read_pinned_plugin,
    read_pinned_raw,
)

HOME_SUBDIR = ".loop-graph-core"
ALLOWLIST_NAME = "plugins.json"


# --- 测试工具 ----------------------------------------------------------------


def _adr_sha256(files: Mapping[str, bytes]) -> str:
    """按 ADR 21 §5.3 独立重算内容哈希（用于核对实现，而不是调用被测函数）。"""
    digest = hashlib.sha256()
    for rel in sorted(files, key=lambda item: item.encode("utf-8")):
        rel_bytes = rel.encode("utf-8")
        content = files[rel]
        digest.update(len(rel_bytes).to_bytes(4, "big"))
        digest.update(rel_bytes)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _dir_sha256(directory: Path) -> str:
    files: dict[str, bytes] = {"plugin.py": (directory / "plugin.py").read_bytes()}
    manifest = directory / "plugin.toml"
    if manifest.is_file():
        files["plugin.toml"] = manifest.read_bytes()
    return _adr_sha256(files)


def _write_plugin(
    directory: Path,
    *,
    name: str,
    version: str = "0.1.0",
    node_type: str = "echo",
    style: str = "decorator",
    api_version: str | None = "1",
    tag: str = "v1",
    extra_top: str = "",
    output_expr: str | None = None,
    manifest: str | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    api_part = "" if api_version is None else f", api_version={api_version!r}"
    expr = output_expr if output_expr is not None else f'state.get("text", "") + ":{tag}"'
    if style == "decorator":
        source = (
            "from loop_graph_core.plugins import Plugin, plugin_node\n"
            f"{extra_top}\n"
            f"@plugin_node({node_type!r})\n"
            f"def build_{node_type}(node):\n"
            "    def run(state):\n"
            f"        return {{{node_type!r}: {expr}}}\n"
            "    return run\n\n"
            f"PLUGIN = Plugin(name={name!r}, version={version!r}{api_part})\n"
        )
    else:
        source = (
            "from loop_graph_core.plugins import Plugin\n"
            f"{extra_top}\n"
            f"def build_{node_type}(node):\n"
            "    def run(state):\n"
            f"        return {{{node_type!r}: {expr}}}\n"
            "    return run\n\n"
            f"PLUGIN = Plugin(name={name!r}, version={version!r}{api_part}, "
            f"nodes={{{node_type!r}: build_{node_type}}})\n"
        )
    (directory / "plugin.py").write_text(source, encoding="utf-8")
    if manifest is not None:
        (directory / "plugin.toml").write_text(manifest, encoding="utf-8")
    return directory


def _allowlist_file(home: Path) -> Path:
    return home / HOME_SUBDIR / ALLOWLIST_NAME


def _rewrite_allowlist(home: Path, entries: dict[str, dict[str, str]]) -> None:
    path = _allowlist_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "enabled": entries}, ensure_ascii=False),
        encoding="utf-8",
    )


def _pin_current_content(home: Path, name: str, directory: Path) -> str:
    """模拟 CLI `reload --refresh`：把 allowlist 的 path/sha 更新为当前内容。"""
    sha = _dir_sha256(directory)
    path = _allowlist_file(home)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["enabled"][name] = {"path": str(directory.resolve()), "sha256": sha}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return sha


def _echo_dag(node_type: str = "echo") -> DagSpec:
    return DagSpec.from_dict(
        {
            "schema_version": 1,
            "entry": "n1",
            "nodes": [{"id": "n1", "type": node_type}],
        }
    )


def _build_echo_compiled(manager: PluginManager, node_type: str = "echo"):
    snapshot = manager.compose_registry()
    spec = build_graph(_echo_dag(node_type), snapshot)
    return compile_graph(spec, max_steps=10, engine="minigraph")


def _install_bridge(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """测试桥模块：插件通过它访问进程内事件（不算插件目录内辅助模块）。"""
    module = types.ModuleType("plugin_test_bridge")
    module.ENTERED = threading.Event()  # type: ignore[attr-defined]
    module.RELEASE = threading.Event()  # type: ignore[attr-defined]
    module.FINISHED = threading.Event()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "plugin_test_bridge", module)
    return module


def _symlink_or_skip(source: Path, target: Path, *, directory: bool = False) -> None:
    try:
        os.symlink(source, target, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:  # Windows 无权限创建符号链接
        pytest.skip(f"当前环境无法创建符号链接：{exc}")


# --- 异常与声明对象 ----------------------------------------------------------


def test_plugin_error_codes_and_details() -> None:
    """8 个子类自动填充固定 code；PluginError 需要显式 code 并携带 details。"""
    assert PluginValidationError("boom").code == "VALIDATION"
    assert PluginPathError("boom").code == "PATH_ESCAPE"
    assert PluginNotFoundError("boom").code == "NOT_FOUND"
    assert PluginDisabledError("boom").code == "DISABLED"
    assert PluginIntegrityError("boom").code == "INTEGRITY"
    assert PluginReloadError("boom").code == "RELOAD_FAILED"
    assert PluginApiVersionError("boom").code == "API_VERSION"
    assert PluginSupersededError("boom").code == "SUPERSEDED"
    root = PluginError("USAGE", "bad args", details={"a": 1})
    assert root.code == "USAGE"
    assert root.details["a"] == 1
    assert str(root) == "bad args"


def test_plugin_error_unknown_code_normalized_with_additional() -> None:
    """未知错误码归一为 VALIDATION，并把原 code 保留在 details.additional。"""
    exc = PluginError("MYSTERY", "boom", details={"k": "v"})
    assert exc.code == "VALIDATION"
    assert exc.details["k"] == "v"
    assert exc.details["additional"] == ("MYSTERY",)


def test_error_code_priority_resolution() -> None:
    """ADR 21 §7.3 的 9 码优先级与统一裁决函数。"""
    assert ERROR_CODE_PRIORITY == (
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
    assert resolve_error_code(["VALIDATION", "API_VERSION"]) == "API_VERSION"
    assert resolve_error_code(["INTEGRITY", "PATH_ESCAPE"]) == "PATH_ESCAPE"
    assert resolve_error_code(["RELOAD_FAILED", "VALIDATION"]) == "VALIDATION"
    assert resolve_error_code(["UNKNOWN", "API_VERSION"]) == "API_VERSION"
    assert resolve_error_code(["UNKNOWN"]) == "VALIDATION"
    assert resolve_error_code([]) == "VALIDATION"


def test_plugin_error_unknown_code_from_plugin_top_level(tmp_path: Path) -> None:
    """插件顶层抛出未知 code 经动态执行归一为 VALIDATION（仍属 9 码集合）。"""
    plugin_dir = _write_plugin(
        tmp_path / "bad-code",
        name="bad-code",
        extra_top=(
            "from loop_graph_core.plugins import PluginError\n"
            "raise PluginError('MYSTERY', 'top-level boom')\n"
        ),
    )
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginError) as excinfo:
        manager.validate_path(plugin_dir)
    assert excinfo.value.code == "VALIDATION"
    assert excinfo.value.details["additional"] == ("MYSTERY",)


def test_plugin_permissions_declared_and_echoed_statically_without_execution(
    tmp_path: Path,
) -> None:
    """Plugin(permissions=...) 与 manifest permissions 回显到静态/动态 PluginInfo，不执行顶层代码。"""
    marker = tmp_path / "probe.txt"
    plugin_dir = _write_plugin(
        tmp_path / "perm-plugin",
        name="perm-plugin",
        extra_top=(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        ),
        manifest='permissions = ["net", "fs.read"]\n',
    )
    # 改写 PLUGIN 声明权限，保持 manifest 一致
    source_path = plugin_dir / "plugin.py"
    source_text = source_path.read_text(encoding="utf-8")
    source_text = source_text.replace(
        "PLUGIN = Plugin(name='perm-plugin', version='0.1.0', api_version='1')",
        "PLUGIN = Plugin(name='perm-plugin', version='0.1.0', api_version='1', permissions=('net', 'fs.read'))",
    )
    source_path.write_text(source_text, encoding="utf-8")
    manager = PluginManager(tmp_path / "home")

    static_info = manager.inspect_path(plugin_dir)
    assert static_info.permissions == ("net", "fs.read")
    assert static_info.dynamic_validated is False
    assert not marker.exists()

    dynamic_info = manager.validate_path(plugin_dir)
    assert dynamic_info.permissions == ("net", "fs.read")
    assert dynamic_info.dynamic_validated is True
    assert marker.exists()


def test_plugin_permissions_mismatch_rejected(tmp_path: Path) -> None:
    plugin_dir = _write_plugin(
        tmp_path / "perm-mismatch",
        name="perm-mismatch",
        manifest='permissions = ["net"]\n',
    )
    source_path = plugin_dir / "plugin.py"
    source_text = source_path.read_text(encoding="utf-8").replace(
        "PLUGIN = Plugin(name='perm-mismatch', version='0.1.0', api_version='1')",
        "PLUGIN = Plugin(name='perm-mismatch', version='0.1.0', api_version='1', permissions=('fs',))",
    )
    source_path.write_text(source_text, encoding="utf-8")
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginValidationError) as excinfo:
        manager.inspect_path(plugin_dir)
    assert excinfo.value.code == "VALIDATION"


def test_dynamic_permissions_empty_runtime_cannot_bypass_manifest_declaration(
    tmp_path: Path,
) -> None:
    """manifest 声明 permissions，运行时动态表达式返回空 -> 动态校验仍按 VALIDATION 拒绝。"""
    plugin_dir = _write_plugin(
        tmp_path / "perm-bypass",
        name="perm-bypass",
        manifest='permissions = ["net"]\n',
    )
    source_path = plugin_dir / "plugin.py"
    source_text = source_path.read_text(encoding="utf-8").replace(
        "PLUGIN = Plugin(name='perm-bypass', version='0.1.0', api_version='1')",
        "def permission_fn():\n"
        "    return ()\n\n"
        "PLUGIN = Plugin(name='perm-bypass', version='0.1.0', api_version='1', "
        "permissions=permission_fn())",
    )
    source_path.write_text(source_text, encoding="utf-8")
    manager = PluginManager(tmp_path / "home")

    # 静态 permissions 表达式不可解析（unknown），不因静态未知放行动态绕过。
    static_info = manager.inspect_path(plugin_dir)
    assert static_info.permissions == ("net",)
    assert static_info.dynamic_validated is False

    with pytest.raises(PluginValidationError) as excinfo:
        manager.validate_path(plugin_dir)
    assert excinfo.value.code == "VALIDATION"


def test_plugin_permissions_one_side_nonempty_rejected(tmp_path: Path) -> None:
    """任一方声明非空 permissions 时两边必须相等（manifest 缺席/空列表都不能绕过）。"""
    no_manifest = _write_plugin(tmp_path / "perm-run-only", name="perm-run-only")
    source_path = no_manifest / "plugin.py"
    source_text = source_path.read_text(encoding="utf-8").replace(
        "PLUGIN = Plugin(name='perm-run-only', version='0.1.0', api_version='1')",
        "PLUGIN = Plugin(name='perm-run-only', version='0.1.0', api_version='1', "
        "permissions=('net',))",
    )
    source_path.write_text(source_text, encoding="utf-8")
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginValidationError) as excinfo:
        manager.validate_path(no_manifest)
    assert excinfo.value.code == "VALIDATION"

    empty_manifest = _write_plugin(
        tmp_path / "perm-empty-manifest",
        name="perm-empty-manifest",
        manifest="permissions = []\n",
    )
    empty_source = (empty_manifest / "plugin.py").read_text(encoding="utf-8").replace(
        "PLUGIN = Plugin(name='perm-empty-manifest', version='0.1.0', api_version='1')",
        "PLUGIN = Plugin(name='perm-empty-manifest', version='0.1.0', api_version='1', "
        "permissions=('net',))",
    )
    (empty_manifest / "plugin.py").write_text(empty_source, encoding="utf-8")
    with pytest.raises(PluginValidationError) as excinfo2:
        manager.validate_path(empty_manifest)
    assert excinfo2.value.code == "VALIDATION"


def test_plugin_object_is_read_only_and_decorator_returns_original() -> None:
    def decorator_factory(node: Any) -> Any:
        return lambda state: {}

    def explicit_factory(node: Any) -> Any:
        return lambda state: {}

    marker = plugin_node("demo")(decorator_factory)
    assert marker is decorator_factory
    plugin = Plugin("p", "1.0.0", nodes={"explicit": explicit_factory})
    assert plugin.api_version == "1"
    assert plugin.nodes["explicit"] is explicit_factory
    with pytest.raises(TypeError):
        plugin.nodes["other"] = explicit_factory  # type: ignore[index]
    with pytest.raises(AttributeError):
        plugin.name = "changed"  # type: ignore[misc]


# --- 静态 / 动态执行时点 -----------------------------------------------------


def test_static_inspect_does_not_execute_dynamic_validate_and_enable_do(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "probe.txt"
    plugin_dir = _write_plugin(
        tmp_path / "probe-plugin",
        name="probe-plugin",
        node_type="probe",
        extra_top=(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        ),
    )
    manager = PluginManager(tmp_path / "home")

    info = manager.inspect_path(plugin_dir)
    assert info.dynamic_validated is False
    assert info.node_names == ("probe",)
    assert not marker.exists()

    # 常规发现 / 状态 / 构图不触发未入 allowlist 的插件代码。
    assert manager.compose_registry().types() == ()
    manager.sync_from_disk()
    assert not marker.exists()

    validated = manager.validate_path(plugin_dir)
    assert validated.dynamic_validated is True
    assert marker.exists()
    assert not _allowlist_file(tmp_path / "home").exists()  # validate 不写 allowlist

    marker.unlink()
    status = manager.enable("probe-plugin", plugin_dir)
    assert status.state == "enabled"
    assert marker.exists()


# --- 路径攻击 / manifest / api_version --------------------------------------


@pytest.mark.parametrize(
    "entry_value",
    [
        "../evil.py",
        "/etc/passwd",
        "C:\\evil.py",
        "\\\\server\\share\\plugin.py",
        "other.py",
        ".",
        "a//plugin.py",
        "a/",
        "\\",
    ],
)
def test_manifest_entry_path_attacks_rejected(tmp_path: Path, entry_value: str) -> None:
    marker = tmp_path / "probe.txt"
    home = tmp_path / "home"
    _rewrite_allowlist(home, {})
    allow_bytes = _allowlist_file(home).read_bytes()
    plugin_dir = _write_plugin(
        tmp_path / "attack",
        name="attack",
        manifest=f"entry = '{entry_value}'\n",
        extra_top=(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        ),
    )
    manager = PluginManager(home)
    for call in (manager.inspect_path, manager.validate_path):
        with pytest.raises(PluginPathError) as excinfo:
            call(plugin_dir)
        assert excinfo.value.code == "PATH_ESCAPE"
    assert not marker.exists()
    assert _allowlist_file(home).read_bytes() == allow_bytes


def test_manifest_error_code_priority_and_additional_details(tmp_path: Path) -> None:
    """manifest 同时含禁用 sha256 与非法 api_version：主码按 §7.3 取 API_VERSION，次要码入 details。"""
    combo = _write_plugin(
        tmp_path / "combo-priority",
        name="combo-priority",
        manifest='sha256 = "deadbeef"\napi_version = "2"\n',
    )
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginApiVersionError) as excinfo:
        manager.inspect_path(combo)
    assert excinfo.value.code == "API_VERSION"
    assert excinfo.value.details["additional"] == ("VALIDATION",)

    path_combo = _write_plugin(
        tmp_path / "path-priority",
        name="path-priority",
        manifest='api_version = "2"\nentry = "../evil.py"\n',
    )
    with pytest.raises(PluginPathError) as excinfo2:
        manager.inspect_path(path_combo)
    assert excinfo2.value.code == "PATH_ESCAPE"
    assert excinfo2.value.details["additional"] == ("API_VERSION",)


def test_manifest_symlink_rejected_without_execution_or_allowlist_write(tmp_path: Path) -> None:
    marker = tmp_path / "probe.txt"
    home = tmp_path / "home"
    _rewrite_allowlist(home, {})
    allow_bytes = _allowlist_file(home).read_bytes()
    plugin_dir = _write_plugin(
        tmp_path / "manifest-link",
        name="manifest-link",
        extra_top=(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        ),
    )
    outside = tmp_path / "outside.toml"
    outside.write_text('name = "manifest-link"\n', encoding="utf-8")
    _symlink_or_skip(outside, plugin_dir / "plugin.toml")
    manager = PluginManager(home)
    for call in (manager.inspect_path, manager.validate_path):
        with pytest.raises(PluginPathError) as excinfo:
            call(plugin_dir)
        assert excinfo.value.code == "PATH_ESCAPE"
    assert not marker.exists()
    assert _allowlist_file(home).read_bytes() == allow_bytes


def test_root_path_intermediate_symlink_component_rejected(tmp_path: Path) -> None:
    marker = tmp_path / "probe.txt"
    home = tmp_path / "home"
    _rewrite_allowlist(home, {})
    allow_bytes = _allowlist_file(home).read_bytes()
    real_parent = tmp_path / "real-parent"
    _write_plugin(
        real_parent / "plug",
        name="plug",
        extra_top=(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        ),
    )
    linked_parent = tmp_path / "linked-parent"
    _symlink_or_skip(real_parent, linked_parent, directory=True)
    attack_path = linked_parent / "plug"
    manager = PluginManager(home)
    for call in (manager.inspect_path, manager.validate_path):
        with pytest.raises(PluginPathError) as excinfo:
            call(attack_path)
        assert excinfo.value.code == "PATH_ESCAPE"
    assert not marker.exists()
    assert _allowlist_file(home).read_bytes() == allow_bytes


@pytest.mark.parametrize("race_target", ["plugin.py", "plugin.toml"])
def test_read_race_replacing_entry_or_manifest_blocks_execution_and_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race_target: str
) -> None:
    """读取后替换入口/manifest：前后签名漂移 → INTEGRITY，探针不执行、allowlist 不变。"""
    marker = tmp_path / "probe.txt"
    home = tmp_path / "home"
    _rewrite_allowlist(home, {})
    allow_path = _allowlist_file(home)
    allow_bytes = allow_path.read_bytes()
    plugin_dir = _write_plugin(
        tmp_path / "read-race",
        name="read-race",
        extra_top=(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        ),
        manifest='name = "read-race"\n',
    )
    target = plugin_dir / race_target
    target_key = os.path.normcase(os.path.abspath(str(target)))
    original_read_bytes = Path.read_bytes
    fired = {"done": False}

    def racing_read_bytes(self: Path) -> bytes:
        data = original_read_bytes(self)
        key = os.path.normcase(os.path.abspath(str(self)))
        if not fired["done"] and key == target_key:
            fired["done"] = True
            replacement = tmp_path / f"replacement-{race_target.replace('.', '-')}"
            if race_target == "plugin.py":
                replacement.write_text(
                    data.decode("utf-8") + "# replacement padding\n" * 2, encoding="utf-8"
                )
            else:
                replacement.write_text(
                    'name = "read-race"\n# replacement padding\n' * 2, encoding="utf-8"
                )
            os.replace(replacement, target)
        return data

    monkeypatch.setattr(Path, "read_bytes", racing_read_bytes)
    manager = PluginManager(home)
    with pytest.raises(PluginIntegrityError) as excinfo:
        manager.enable("read-race", plugin_dir)
    assert excinfo.value.code == "INTEGRITY"
    assert fired["done"] is True
    assert not marker.exists()
    assert allow_path.read_bytes() == allow_bytes


def test_symlink_root_and_entry_rejected(tmp_path: Path) -> None:
    outside = _write_plugin(tmp_path / "outside", name="outside-plugin")
    manager = PluginManager(tmp_path / "home")

    root_link = tmp_path / "root-link"
    _symlink_or_skip(outside, root_link, directory=True)
    with pytest.raises(PluginPathError) as excinfo:
        manager.inspect_path(root_link)
    assert excinfo.value.code == "PATH_ESCAPE"

    linked_root = tmp_path / "linked-entry-root"
    linked_root.mkdir()
    _symlink_or_skip(outside / "plugin.py", linked_root / "plugin.py")
    with pytest.raises(PluginPathError) as excinfo2:
        manager.inspect_path(linked_root)
    assert excinfo2.value.code == "PATH_ESCAPE"


def test_bad_app_dir_escape_rejected(tmp_path: Path) -> None:
    with pytest.raises(PluginPathError) as excinfo:
        PluginManager(tmp_path, app_dir="../escape")
    assert excinfo.value.code == "PATH_ESCAPE"


def test_manifest_sha256_rejected_and_unknown_field_warns(tmp_path: Path) -> None:
    bad = _write_plugin(
        tmp_path / "sha-plugin",
        name="sha-plugin",
        manifest='sha256 = "deadbeef"\n',
    )
    warned = _write_plugin(
        tmp_path / "unknown-plugin",
        name="unknown-plugin",
        manifest="mystery_field = 1\n",
    )
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginValidationError) as excinfo:
        manager.inspect_path(bad)
    assert excinfo.value.code == "VALIDATION"

    with pytest.warns(UserWarning, match="未知字段"):
        info = manager.inspect_path(warned)
    assert info.name == "unknown-plugin"


@pytest.mark.parametrize("api_literal", ['"2"', '"1.0"', "1"])
def test_plugin_api_version_must_be_exact_string_one(tmp_path: Path, api_literal: str) -> None:
    plugin_dir = tmp_path / "api-plugin"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.py").write_text(
        "from loop_graph_core.plugins import Plugin\n"
        f"PLUGIN = Plugin(name='api-plugin', version='1', api_version={api_literal})\n",
        encoding="utf-8",
    )
    manager = PluginManager(tmp_path / "home")
    for call in (manager.inspect_path, manager.validate_path):
        with pytest.raises(PluginApiVersionError) as excinfo:
            call(plugin_dir)
        assert excinfo.value.code == "API_VERSION"


@pytest.mark.parametrize("manifest_api", ['api_version = "2"\n', "api_version = 1\n"])
def test_manifest_api_version_rejected(tmp_path: Path, manifest_api: str) -> None:
    plugin_dir = _write_plugin(
        tmp_path / "manifest-api",
        name="manifest-api",
        manifest=manifest_api,
    )
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginApiVersionError) as excinfo:
        manager.inspect_path(plugin_dir)
    assert excinfo.value.code == "API_VERSION"


def test_manifest_name_version_mismatch_and_unsupported_extension(tmp_path: Path) -> None:
    manager = PluginManager(tmp_path / "home")
    mismatch = _write_plugin(
        tmp_path / "mismatch",
        name="mismatch",
        manifest='name = "other"\n',
    )
    with pytest.raises(PluginValidationError) as excinfo:
        manager.inspect_path(mismatch)
    assert excinfo.value.code == "VALIDATION"

    bad_ext = _write_plugin(
        tmp_path / "badext",
        name="badext",
        manifest='extension_points = ["llm"]\n',
    )
    with pytest.raises(PluginValidationError) as excinfo2:
        manager.inspect_path(bad_ext)
    assert excinfo2.value.code == "VALIDATION"


def test_decorator_and_nodes_conflict_rejected(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "conflict"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.py").write_text(
        "from loop_graph_core.plugins import Plugin, plugin_node\n\n"
        "@plugin_node('echo')\n"
        "def build(node):\n"
        "    return lambda state: {}\n\n"
        "def other(node):\n"
        "    return lambda state: {}\n\n"
        "PLUGIN = Plugin(name='conflict', version='1', nodes={'echo': other})\n",
        encoding="utf-8",
    )
    manager = PluginManager(tmp_path / "home")
    for call in (manager.inspect_path, manager.validate_path):
        with pytest.raises(PluginValidationError) as excinfo:
            call(plugin_dir)
        assert excinfo.value.code == "VALIDATION"


def test_local_helper_module_import_statically_rejected(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "helper-plugin"
    plugin_dir.mkdir()
    (plugin_dir / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    (plugin_dir / "plugin.py").write_text(
        "import helper\n"
        "from loop_graph_core.plugins import Plugin\n"
        "PLUGIN = Plugin(name='helper-plugin', version='1')\n",
        encoding="utf-8",
    )
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginValidationError) as excinfo:
        manager.inspect_path(plugin_dir)
    assert excinfo.value.code == "VALIDATION"


def test_plugin_dir_not_added_to_sys_path(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "no-syspath"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.py").write_text(
        "import sys\n"
        "from loop_graph_core.plugins import Plugin\n"
        f"if {str(plugin_dir)!r} in sys.path:\n"
        "    raise RuntimeError('plugin dir leaked into sys.path')\n"
        "PLUGIN = Plugin(name='no-syspath', version='1')\n",
        encoding="utf-8",
    )
    manager = PluginManager(tmp_path / "home")
    info = manager.validate_path(plugin_dir)
    assert info.dynamic_validated is True


# --- pinned bytes / TOCTOU ---------------------------------------------------


def test_self_modifying_plugin_executes_pinned_bytes_and_drift_blocks_reload(
    tmp_path: Path,
) -> None:
    plugin_dir = tmp_path / "self-mod"
    plugin_dir.mkdir()
    target = plugin_dir / "plugin.py"
    source = (
        "from pathlib import Path\n"
        "from loop_graph_core.plugins import Plugin, plugin_node\n\n"
        f"Path({str(target)!r}).write_text('TAMPERED = True\\n', encoding='utf-8')\n\n"
        "@plugin_node('echo')\n"
        "def build(node):\n"
        "    return lambda state: {'echo': 'pinned-v1'}\n\n"
        "PLUGIN = Plugin(name='self-mod', version='0.1.0')\n"
    )
    target.write_text(source, encoding="utf-8")
    original_bytes = target.read_bytes()
    manager = PluginManager(tmp_path / "home")
    status = manager.enable("self-mod", plugin_dir)
    assert status.active_sha256 == _adr_sha256({"plugin.py": original_bytes})
    assert target.read_text(encoding="utf-8") == "TAMPERED = True\n"
    # 执行的是已校验的 pinned bytes，而不是读完后被插件改写的文件。
    compiled = _build_echo_compiled(manager)
    assert compiled.invoke({"text": "x"})["echo"] == "pinned-v1"
    # reload 重读磁盘发现哈希漂移 -> INTEGRITY，旧代际继续服务（rolled_back）。
    with pytest.raises(PluginIntegrityError) as excinfo:
        manager.reload("self-mod")
    assert excinfo.value.code == "INTEGRITY"
    after = manager.status("self-mod")
    assert after.state == "rolled_back"
    assert after.active_sha256 == status.active_sha256
    assert compiled.invoke({"text": "x"})["echo"] == "pinned-v1"


def test_path_drift_during_read_fails_closed_with_integrity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin_dir = _write_plugin(tmp_path / "drift", name="drift-plugin")
    original_read_bytes = Path.read_bytes
    triggered = {"done": False}

    def flaky_read_bytes(self: Path) -> bytes:
        data = original_read_bytes(self)
        if not triggered["done"] and self == plugin_dir / "plugin.py":
            triggered["done"] = True
            self.write_text(
                "from loop_graph_core.plugins import Plugin\n"
                "PLUGIN = Plugin(name='drift-plugin', version='1')\n"
                "# padded to change size\n",
                encoding="utf-8",
            )
        return data

    monkeypatch.setattr(Path, "read_bytes", flaky_read_bytes)
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginIntegrityError) as excinfo:
        manager.inspect_path(plugin_dir)
    assert excinfo.value.code == "INTEGRITY"


def test_read_pinned_raw_reports_hash_before_invalid_manifest_and_inspects_same_bytes(
    tmp_path: Path,
) -> None:
    """manifest 错误不遮蔽哈希：raw 读取先给出 sha；inspect_pinned 用同一 pinned bytes 出静态信息。"""
    marker = tmp_path / "probe.txt"
    plugin_dir = _write_plugin(
        tmp_path / "pinned-static",
        name="pinned-static",
        manifest='api_version = "2"\nsha256 = "deadbeef"\n',
        extra_top=(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        ),
    )
    expected_sha = _dir_sha256(plugin_dir)
    pinned = read_pinned_raw(plugin_dir)
    assert pinned.sha256 == expected_sha
    assert pinned.manifest is None
    assert pinned.entry_bytes == (plugin_dir / "plugin.py").read_bytes()
    assert pinned.manifest_bytes == (plugin_dir / "plugin.toml").read_bytes()
    assert not marker.exists()
    with pytest.raises(PluginApiVersionError) as excinfo:
        inspect_pinned(pinned)
    assert excinfo.value.code == "API_VERSION"
    assert excinfo.value.details["additional"] == ("VALIDATION",)
    with pytest.raises(PluginApiVersionError):
        read_pinned_plugin(plugin_dir)
    assert not marker.exists()

    valid_dir = _write_plugin(
        tmp_path / "pinned-valid",
        name="pinned-valid",
        manifest='permissions = ["net"]\n',
        extra_top=(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        ),
    )
    valid_source = (valid_dir / "plugin.py").read_text(encoding="utf-8").replace(
        "PLUGIN = Plugin(name='pinned-valid', version='0.1.0', api_version='1')",
        "PLUGIN = Plugin(name='pinned-valid', version='0.1.0', api_version='1', permissions=('net',))",
    )
    (valid_dir / "plugin.py").write_text(valid_source, encoding="utf-8")
    valid_pinned = read_pinned_raw(valid_dir)
    # 读取后改写磁盘不应影响 inspect_pinned（不重读路径）。
    (valid_dir / "plugin.py").write_text(
        "from loop_graph_core.plugins import Plugin\n"
        "PLUGIN = Plugin(name='pinned-valid', version='9.9.9')\n",
        encoding="utf-8",
    )
    info = inspect_pinned(valid_pinned)
    assert info.name == "pinned-valid"
    assert info.version == "0.1.0"
    assert info.permissions == ("net",)
    assert info.node_names == ("echo",)
    assert info.dynamic_validated is False
    assert not marker.exists()


def test_read_pinned_raw_invalid_manifest_toml_still_hashes(tmp_path: Path) -> None:
    plugin_dir = _write_plugin(
        tmp_path / "bad-toml",
        name="bad-toml",
        manifest="not = [toml\n",
    )
    pinned = read_pinned_raw(plugin_dir)
    assert pinned.sha256 == _dir_sha256(plugin_dir)
    with pytest.raises(PluginValidationError) as excinfo:
        inspect_pinned(pinned)
    assert excinfo.value.code == "VALIDATION"


# --- E2E：两种声明 -> compose -> build -> compile -> invoke -----------------


@pytest.mark.parametrize("style", ["decorator", "nodes"])
def test_e2e_decorator_and_explicit_nodes(tmp_path: Path, style: str) -> None:
    node_type = f"echo_{style}"
    plugin_dir = _write_plugin(
        tmp_path / f"e2e-{style}",
        name=f"e2e-{style}",
        node_type=node_type,
        style=style,
        tag="v1",
    )
    manager = PluginManager(tmp_path / "home")
    info = manager.inspect_path(plugin_dir)
    assert info.node_names == (node_type,)
    manager.enable(f"e2e-{style}", plugin_dir)
    snapshot = manager.compose_registry()
    assert node_type in snapshot.types()
    spec = build_graph(_echo_dag(node_type), snapshot)
    compiled = compile_graph(spec, max_steps=10, engine="minigraph")
    result = compiled.invoke({"text": "hello"})
    assert result[node_type] == "hello:v1"

    if HAS_LANGGRAPH:
        lg = compile_graph(spec, max_steps=10, engine="langgraph")
        assert lg.invoke({"text": "hello"})[node_type] == result[node_type]


def test_node_type_conflicts_with_static_registry_and_other_plugin(tmp_path: Path) -> None:
    plugin_a = _write_plugin(tmp_path / "plug-a", name="plug-a", node_type="echo")
    plugin_b = _write_plugin(tmp_path / "plug-b", name="plug-b", node_type="echo")
    manager = PluginManager(tmp_path / "home")

    static = NodeRegistry()
    static.register("echo", lambda node: (lambda state: {}))
    manager.enable("plug-a", plugin_a)
    with pytest.raises(PluginValidationError) as excinfo:
        manager.compose_registry(static)
    assert excinfo.value.code == "VALIDATION"

    manager.enable("plug-b", plugin_b)
    with pytest.raises(PluginValidationError) as excinfo2:
        manager.compose_registry()
    assert excinfo2.value.code == "VALIDATION"


# --- 磁盘控制面分离与热插拔 --------------------------------------------------


def test_disk_control_plane_separation_sync_before_after(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugin_dir = _write_plugin(tmp_path / "controlled", name="controlled", tag="v1")
    host = PluginManager(home)
    cli = PluginManager(home)

    host.enable("controlled", plugin_dir)
    old_sha = host.status("controlled").active_sha256
    old_graph = _build_echo_compiled(host)
    assert old_graph.invoke({"text": "x"})["echo"] == "x:v1"

    # 改内容并模拟 CLI `reload --refresh`：只改磁盘 allowlist，宿主未同步前仍跑旧代际。
    _write_plugin(plugin_dir, name="controlled", tag="v2")
    cli.enable("controlled", plugin_dir, refresh=True)
    unsynced = host.status("controlled")
    assert unsynced.state == "enabled"
    assert unsynced.active_sha256 == old_sha
    assert _build_echo_compiled(host).invoke({"text": "x"})["echo"] == "x:v1"

    sync_result = host.sync_from_disk()
    assert "controlled" in sync_result.applied
    synced = host.status("controlled")
    assert synced.active_sha256 != old_sha
    assert _build_echo_compiled(host).invoke({"text": "x"})["echo"] == "x:v2"
    assert old_graph.invoke({"text": "x"})["echo"] == "x:v1"

    # CLI disable 只改磁盘：宿主同步前仍服务，同步后新构图拒绝、旧图仍可用。
    compiled_v2 = _build_echo_compiled(host)
    cli.disable("controlled")
    assert host.status("controlled").state == "enabled"
    assert _build_echo_compiled(host).invoke({"text": "x"})["echo"] == "x:v2"
    disable_result = host.sync_from_disk()
    assert "controlled" in disable_result.applied
    assert host.status("controlled").state == "disabled"
    with pytest.raises(PluginDisabledError) as excinfo:
        host.compose_registry().resolve("echo")
    assert excinfo.value.code == "DISABLED"
    assert compiled_v2.invoke({"text": "x"})["echo"] == "x:v2"


def test_enable_then_disable_rejects_new_graph_keeps_old(tmp_path: Path) -> None:
    manager = PluginManager(tmp_path / "home")
    plugin_dir = _write_plugin(tmp_path / "toggle", name="toggle", tag="v1")
    assert manager.compose_registry().types() == ()
    manager.enable("toggle", plugin_dir)
    compiled = _build_echo_compiled(manager)
    assert compiled.invoke({"text": "a"})["echo"] == "a:v1"

    disabled = manager.disable("toggle")
    assert disabled.state == "disabled"
    assert disabled.enabled is False
    with pytest.raises(PluginDisabledError) as excinfo:
        build_graph(_echo_dag(), manager.compose_registry())
    assert excinfo.value.code == "DISABLED"
    assert compiled.invoke({"text": "a"})["echo"] == "a:v1"

    reenabled = manager.enable("toggle", plugin_dir)
    assert reenabled.state == "enabled"
    assert _build_echo_compiled(manager).invoke({"text": "a"})["echo"] == "a:v1"


@pytest.mark.parametrize(
    ("case", "expected_cls", "expected_code"),
    [
        ("api_version", PluginApiVersionError, "API_VERSION"),
        ("syntax", PluginValidationError, "VALIDATION"),
        ("runtime", PluginReloadError, "RELOAD_FAILED"),
    ],
)
def test_reload_failure_rolls_back_with_root_cause(
    tmp_path: Path,
    case: str,
    expected_cls: type[BaseException],
    expected_code: str,
) -> None:
    home = tmp_path / "home"
    plugin_dir = _write_plugin(tmp_path / "rollback", name="rollback", tag="v1")
    manager = PluginManager(home)
    old_status: PluginStatus = manager.enable("rollback", plugin_dir)
    old_sha = old_status.active_sha256
    old_graph = _build_echo_compiled(manager)

    if case == "api_version":
        _write_plugin(plugin_dir, name="rollback", tag="v2", api_version="2")
    elif case == "syntax":
        (plugin_dir / "plugin.py").write_text("def broken(:\n", encoding="utf-8")
    else:
        (plugin_dir / "plugin.py").write_text(
            "from loop_graph_core.plugins import Plugin\n"
            "raise RuntimeError('boom')\n"
            "PLUGIN = Plugin(name='rollback', version='0.2.0')\n",
            encoding="utf-8",
        )
    new_sha = _pin_current_content(home, "rollback", plugin_dir)
    assert new_sha != old_sha

    with pytest.raises(expected_cls) as excinfo:
        manager.reload("rollback")
    assert getattr(excinfo.value, "code", None) == expected_code
    status = manager.status("rollback")
    assert status.state == "rolled_back"
    assert status.enabled is True
    assert status.active_sha256 == old_sha
    assert status.sha256 == new_sha
    assert status.last_error_code == expected_code
    assert old_graph.invoke({"text": "x"})["echo"] == "x:v1"
    assert _build_echo_compiled(manager).invoke({"text": "x"})["echo"] == "x:v1"


def test_reload_allowlist_write_failure_is_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """reload 写 allowlist 失败：内存状态/活动代际/state_version 完全保持旧值。"""
    home = tmp_path / "home"
    plugin_dir = _write_plugin(tmp_path / "reload-atomic", name="reload-atomic", tag="v1")
    other_dir = tmp_path / "reload-other"
    manager = PluginManager(home)
    old_status = manager.enable("reload-atomic", plugin_dir)
    old_sha = old_status.active_sha256
    old_path = old_status.path
    old_version = old_status.state_version
    old_graph = _build_echo_compiled(manager)
    assert old_graph.invoke({"text": "x"})["echo"] == "x:v1"

    # v2 内容写入两处；allowlist pinned 到新哈希但 path 仍为旧目录（reload 换 path 时需重写）。
    _write_plugin(plugin_dir, name="reload-atomic", tag="v2")
    _write_plugin(other_dir, name="reload-atomic", tag="v2")
    new_sha = _pin_current_content(home, "reload-atomic", plugin_dir)
    assert new_sha != old_sha

    def failing_write(entries: Mapping[str, Any]) -> None:
        raise PluginReloadError("allowlist 写入失败（测试注入）")

    monkeypatch.setattr(manager, "_write_allowlist", failing_write)
    with pytest.raises(PluginReloadError) as excinfo:
        manager.reload("reload-atomic", path=other_dir)
    assert excinfo.value.code == "RELOAD_FAILED"

    after = manager.status("reload-atomic")
    assert after.state == "enabled"
    assert after.active_sha256 == old_sha
    assert after.path == old_path
    assert after.state_version == old_version
    assert after.sha256 == old_sha
    assert old_graph.invoke({"text": "x"})["echo"] == "x:v1"
    assert _build_echo_compiled(manager).invoke({"text": "x"})["echo"] == "x:v1"


def test_reload_skips_allowlist_rewrite_when_path_and_pinned_hash_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """路径与 pinned 哈希都未变时，reload 不做无意义的 allowlist 重写。"""
    home = tmp_path / "home"
    plugin_dir = _write_plugin(tmp_path / "reload-skip", name="reload-skip", tag="v1")
    manager = PluginManager(home)
    manager.enable("reload-skip", plugin_dir)
    old_graph = _build_echo_compiled(manager)
    assert old_graph.invoke({"text": "x"})["echo"] == "x:v1"

    _write_plugin(plugin_dir, name="reload-skip", tag="v2")
    _pin_current_content(home, "reload-skip", plugin_dir)

    def fail_write(entries: Mapping[str, Any]) -> None:
        raise AssertionError("路径与 pinned 哈希未变时不应重写 allowlist")

    monkeypatch.setattr(manager, "_write_allowlist", fail_write)
    reloaded = manager.reload("reload-skip")
    assert reloaded.state == "enabled"
    assert _build_echo_compiled(manager).invoke({"text": "x"})["echo"] == "x:v2"
    assert old_graph.invoke({"text": "x"})["echo"] == "x:v1"


def test_sync_failure_records_rolled_back_and_skips_on_repeat(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugin_dir = _write_plugin(tmp_path / "sync-fail", name="sync-fail", tag="v1")
    manager = PluginManager(home)
    old_sha = manager.enable("sync-fail", plugin_dir).active_sha256
    _write_plugin(plugin_dir, name="sync-fail", tag="v2", api_version="2")
    _pin_current_content(home, "sync-fail", plugin_dir)

    first = manager.sync_from_disk()
    assert first.applied == ()
    assert len(first.failures) == 1
    assert first.failures[0].plugin == "sync-fail"
    assert first.failures[0].code == "API_VERSION"
    status = manager.status("sync-fail")
    assert status.state == "rolled_back"
    assert status.active_sha256 == old_sha
    assert _build_echo_compiled(manager).invoke({"text": "x"})["echo"] == "x:v1"

    second = manager.sync_from_disk()
    assert "sync-fail" in second.skipped
    assert second.failures == ()


def test_sync_removal_abandoned_when_concurrent_enable_updates_state_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sync 读到 allowlist 缺条目后暂停，期间 enable 改写；旧移除必须放弃并按磁盘收敛。"""
    home = tmp_path / "home"
    plugin_dir = _write_plugin(tmp_path / "sync-race", name="sync-race", tag="v1")
    manager = PluginManager(home)
    manager.enable("sync-race", plugin_dir)
    _rewrite_allowlist(home, {})  # 磁盘快照缺条目，内存仍 enabled（模拟外部移除）

    original_read = manager._read_allowlist
    read_missing = threading.Event()
    release_sync = threading.Event()
    sync_ident: dict[str, int] = {}
    blocked_once = {"done": False}

    def hooked_read() -> dict[str, Any]:
        result = original_read()
        if (
            not blocked_once["done"]
            and sync_ident.get("id") == threading.get_ident()
            and "sync-race" not in result
        ):
            blocked_once["done"] = True
            read_missing.set()
            assert release_sync.wait(timeout=5)
        return result

    monkeypatch.setattr(manager, "_read_allowlist", hooked_read)

    outcome: dict[str, Any] = {}

    def worker() -> None:
        sync_ident["id"] = threading.get_ident()
        try:
            outcome["result"] = manager.sync_from_disk()
        except BaseException as exc:  # noqa: BLE001 - 收集线程异常供断言
            outcome["err"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    assert read_missing.wait(timeout=5)
    # 跨进程锁内同步期间，同进程 manager.enable 会等待锁；用直接磁盘写入模拟
    # 独立进程在快照读取后写回条目（防御性磁盘重检路径）。
    _pin_current_content(home, "sync-race", plugin_dir)
    release_sync.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert "err" not in outcome
    assert "sync-race" in manager._read_allowlist()
    status = manager.status("sync-race")
    assert status.state == "enabled"
    assert _build_echo_compiled(manager).invoke({"text": "x"})["echo"] == "x:v1"


@pytest.mark.parametrize("removal", ["disable", "disk_remove"])
def test_sync_snapshot_with_entry_abandoned_after_removal_does_not_execute_or_resurrect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, removal: str
) -> None:
    """读取 allowlist 快照后条目被 disable / 独立 CLI 移除：旧快照条目必须放弃，不执行也不重新启用。"""
    marker = tmp_path / "probe.txt"
    home = tmp_path / "home"
    plugin_dir = _write_plugin(
        tmp_path / "sync-stale-entry",
        name="sync-stale-entry",
        extra_top=(
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
        ),
    )
    manager = PluginManager(home)
    manager.enable("sync-stale-entry", plugin_dir)
    assert marker.exists()
    marker.unlink()

    original_read = manager._read_allowlist
    snapshot_read = threading.Event()
    release_sync = threading.Event()
    blocked_once = {"done": False}

    def hooked_read() -> dict[str, Any]:
        result = original_read()
        if not blocked_once["done"] and "sync-stale-entry" in result:
            blocked_once["done"] = True
            snapshot_read.set()
            assert release_sync.wait(timeout=5)
        return result

    monkeypatch.setattr(manager, "_read_allowlist", hooked_read)
    outcome: dict[str, Any] = {}

    def worker() -> None:
        try:
            outcome["result"] = manager.sync_from_disk()
        except BaseException as exc:  # noqa: BLE001 - 收集线程异常供断言
            outcome["err"] = exc

    thread = threading.Thread(target=worker)
    thread.start()
    assert snapshot_read.wait(timeout=5)
    # 跨进程锁内同步期间，CLI/manager.disable 会等待锁；直接写盘模拟旧快照后的外部移除。
    _rewrite_allowlist(home, {})
    release_sync.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert "err" not in outcome
    result = outcome["result"]
    assert "sync-stale-entry" in result.skipped
    assert result.failures == ()
    assert not marker.exists()
    status = manager.status("sync-stale-entry")
    assert status.state == "disabled"
    assert status.enabled is False
    assert status.active_sha256 is None
    assert "sync-stale-entry" not in manager._read_allowlist()
    assert manager.compose_registry().types() == ()


@pytest.mark.parametrize("action", ["reload", "disable"])
def test_inflight_node_execution_not_interrupted_by_reload_or_disable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    bridge = _install_bridge(monkeypatch)
    home = tmp_path / "home"
    plugin_dir = tmp_path / "blocking"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.py").write_text(
        "import plugin_test_bridge as bridge\n"
        "from loop_graph_core.plugins import Plugin, plugin_node\n\n"
        "@plugin_node('blocking')\n"
        "def build(node):\n"
        "    def run(state):\n"
        "        bridge.ENTERED.set()\n"
        "        bridge.RELEASE.wait(timeout=5)\n"
        "        bridge.FINISHED.set()\n"
        "        return {'blocking': 'done'}\n"
        "    return run\n\n"
        "PLUGIN = Plugin(name='blocking', version='0.1.0')\n",
        encoding="utf-8",
    )
    manager = PluginManager(home)
    manager.enable("blocking", plugin_dir)
    snapshot = manager.compose_registry()
    spec = build_graph(_echo_dag("blocking"), snapshot)
    compiled = compile_graph(spec, max_steps=10, engine="minigraph")

    result: dict[str, Any] = {}

    def invoke() -> None:
        try:
            result["out"] = compiled.invoke({"text": "x"})
        except BaseException as exc:  # noqa: BLE001 - 失败时保留证据
            result["err"] = exc

    worker = threading.Thread(target=invoke)
    worker.start()
    assert bridge.ENTERED.wait(timeout=5)  # type: ignore[attr-defined]

    if action == "reload":
        _write_plugin(plugin_dir, name="blocking", node_type="blocking", tag="v2")
        _pin_current_content(home, "blocking", plugin_dir)
        reloaded = manager.reload("blocking")
        assert reloaded.state == "enabled"
    else:
        disabled = manager.disable("blocking")
        assert disabled.state == "disabled"

    assert worker.is_alive()  # 在途线程未被打断 / 强杀
    bridge.RELEASE.set()  # type: ignore[attr-defined]
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert "err" not in result
    assert result["out"]["blocking"] == "done"
    assert bridge.FINISHED.is_set()  # type: ignore[attr-defined]

    if action == "reload":
        assert (
            _build_echo_compiled(manager, "blocking").invoke({"text": "x"})["blocking"]
            == "x:v2"
        )
    else:
        assert compiled.invoke({"text": "x"})["blocking"] == "done"
        with pytest.raises(PluginDisabledError):
            manager.compose_registry().resolve("blocking")


def test_reload_superseded_by_disable_without_resurrection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge = _install_bridge(monkeypatch)
    home = tmp_path / "home"
    plugin_dir = _write_plugin(tmp_path / "race", name="race", tag="v1")
    manager = PluginManager(home)
    manager.enable("race", plugin_dir)
    old_sha = manager.status("race").active_sha256

    # v2 顶层阻塞在 reload 的锁外加载阶段，制造 reload vs disable 屏障。
    (plugin_dir / "plugin.py").write_text(
        "import plugin_test_bridge as bridge\n"
        "from loop_graph_core.plugins import Plugin, plugin_node\n"
        "bridge.ENTERED.set()\n"
        "bridge.RELEASE.wait(timeout=5)\n\n"
        "@plugin_node('echo')\n"
        "def build(node):\n"
        "    return lambda state: {'echo': 'v2'}\n\n"
        "PLUGIN = Plugin(name='race', version='0.2.0')\n",
        encoding="utf-8",
    )
    _pin_current_content(home, "race", plugin_dir)

    outcome: dict[str, Any] = {}

    def do_reload() -> None:
        try:
            outcome["status"] = manager.reload("race")
        except BaseException as exc:  # noqa: BLE001 - 收集线程异常供断言
            outcome["err"] = exc

    worker = threading.Thread(target=do_reload)
    worker.start()
    assert bridge.ENTERED.wait(timeout=5)  # type: ignore[attr-defined]
    disabled = manager.disable("race")
    assert disabled.state == "disabled"
    version_after_disable = disabled.state_version
    bridge.RELEASE.set()  # type: ignore[attr-defined]
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert isinstance(outcome.get("err"), PluginSupersededError)
    assert outcome["err"].code == "SUPERSEDED"
    status = manager.status("race")
    assert status.state == "disabled"
    assert status.active_sha256 is None
    assert status.state_version == version_after_disable
    with pytest.raises(PluginDisabledError):
        manager.compose_registry().resolve("echo")
    assert old_sha is not None


# --- 并发与代际隔离补充 ------------------------------------------------------


def test_compose_barrier_build_graph_does_not_mix_generations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge = _install_bridge(monkeypatch)
    home = tmp_path / "home"
    plugin_dir = tmp_path / "barrier"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.py").write_text(
        "import plugin_test_bridge as bridge\n"
        "from loop_graph_core.plugins import Plugin, plugin_node\n"
        "TAG = 'v1'\n\n"
        "@plugin_node('node_a')\n"
        "def build_a(node):\n"
        "    bridge.ENTERED.set()\n"
        "    bridge.RELEASE.wait(timeout=5)\n"
        "    return lambda state: {'a': TAG}\n\n"
        "@plugin_node('node_b')\n"
        "def build_b(node):\n"
        "    return lambda state: {'b': TAG}\n\n"
        "PLUGIN = Plugin(name='barrier', version='0.1.0')\n",
        encoding="utf-8",
    )
    manager = PluginManager(home)
    manager.enable("barrier", plugin_dir)
    snapshot = manager.compose_registry()
    dag = DagSpec.from_dict(
        {
            "schema_version": 1,
            "entry": "n1",
            "nodes": [
                {"id": "n1", "type": "node_a"},
                {"id": "n2", "type": "node_b"},
            ],
            "edges": [["n1", "n2"]],
        }
    )
    built: dict[str, Any] = {}

    def build() -> None:
        try:
            built["spec"] = build_graph(dag, snapshot)
        except BaseException as exc:  # noqa: BLE001 - 收集线程异常供断言
            built["err"] = exc

    worker = threading.Thread(target=build)
    worker.start()
    assert bridge.ENTERED.wait(timeout=5)  # type: ignore[attr-defined]

    # 构图阻塞在解析 node_a 时热更新到 v2；旧快照的 node_b 仍应来自 v1。
    (plugin_dir / "plugin.py").write_text(
        "from loop_graph_core.plugins import Plugin, plugin_node\n"
        "TAG = 'v2'\n\n"
        "@plugin_node('node_a')\n"
        "def build_a(node):\n"
        "    return lambda state: {'a': TAG}\n\n"
        "@plugin_node('node_b')\n"
        "def build_b(node):\n"
        "    return lambda state: {'b': TAG}\n\n"
        "PLUGIN = Plugin(name='barrier', version='0.2.0')\n",
        encoding="utf-8",
    )
    _pin_current_content(home, "barrier", plugin_dir)
    reloaded = manager.reload("barrier")
    assert reloaded.state == "enabled"
    bridge.RELEASE.set()  # type: ignore[attr-defined]
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert "err" not in built
    old_compiled = compile_graph(built["spec"], max_steps=10, engine="minigraph")
    old_out = old_compiled.invoke({})
    assert (old_out["a"], old_out["b"]) == ("v1", "v1")

    new_compiled = build_graph(dag, manager.compose_registry())
    new_out = compile_graph(new_compiled, max_steps=10, engine="minigraph").invoke({})
    assert (new_out["a"], new_out["b"]) == ("v2", "v2")


def test_graph_spec_freezes_only_nodes_and_keeps_edge_mappings_mutable() -> None:
    """仅为兼容冻结 nodes；edges/conditional/parallel 保持原有可变映射语义。"""
    invoked: list[str] = []

    def make_node(label: str):
        def node(state: Mapping[str, Any]) -> dict[str, Any]:
            invoked.append(label)
            return {"last": label}

        return node

    def router_a(state: Mapping[str, Any]) -> str:
        return END

    def router_b(state: Mapping[str, Any]) -> str:
        return END

    nodes = {"a": make_node("a"), "b": make_node("b"), "c": make_node("c"), "d": make_node("d")}
    edges: dict[str, str] = {"b": END, "c": END}
    conditional: dict[str, Any] = {"d": router_a}
    parallel: dict[str, tuple[str, ...]] = {"a": ("b", "c")}
    spec = GraphSpec(
        entry="a",
        nodes=nodes,
        edges=edges,
        conditional_edges=conditional,
        parallel_edges=parallel,
    )

    nodes["e"] = make_node("e")
    assert set(spec.nodes) == {"a", "b", "c", "d"}
    with pytest.raises(TypeError):
        spec.nodes["e"] = make_node("e")  # type: ignore[index]

    # 传入的原始 dict 与 spec 上的映射仍可修改（旧语义）。
    edges["b"] = "c"
    assert spec.edges["b"] == "c"
    spec.edges["b"] = END
    assert spec.edges["b"] == END

    conditional["d"] = router_b
    assert spec.conditional_edges["d"] is router_b
    spec.conditional_edges["d"] = router_a
    assert spec.conditional_edges["d"] is router_a

    parallel["a"] = ("b", "c", "d")
    assert spec.parallel_edges["a"] == ("b", "c", "d")
    spec.parallel_edges["a"] = ("b", "c")
    assert spec.parallel_edges["a"] == ("b", "c")

    # 编译图固定编译时副本，不受后续映射修改影响。
    def simple_node(state: Mapping[str, Any]) -> dict[str, Any]:
        invoked.append("simple-a")
        return {"last": "simple-a"}

    def skipped_node(state: Mapping[str, Any]) -> dict[str, Any]:
        invoked.append("simple-b")
        return {"last": "simple-b"}

    plain_edges: dict[str, str] = {"s1": END}
    plain_spec = GraphSpec(
        entry="s1",
        nodes={"s1": simple_node, "s2": skipped_node},
        edges=plain_edges,
    )
    compiled = compile_graph(plain_spec, max_steps=5, engine="minigraph")
    plain_edges["s1"] = "s2"
    assert plain_spec.edges["s1"] == "s2"
    plain_spec.edges["s1"] = END
    assert plain_spec.edges["s1"] == END
    plain_spec.edges["s1"] = "s2"
    invoked.clear()
    result = compiled.invoke({})
    assert invoked == ["simple-a"]
    assert result["last"] == "simple-a"


def test_compiled_graph_isolated_from_source_spec_and_manager(tmp_path: Path) -> None:
    def old_node(state: Mapping[str, Any]) -> dict[str, Any]:
        return {"which": "old"}

    def new_node(state: Mapping[str, Any]) -> dict[str, Any]:
        return {"which": "new"}

    nodes_map = {"n": old_node}
    spec = GraphSpec(entry="n", nodes=nodes_map, edges={"n": END})
    compiled = compile_graph(spec, max_steps=3, engine="minigraph")
    nodes_map["n"] = new_node
    # 即便绕过 frozen dataclass 替换源 spec.nodes，已编译图仍固定原 callable 集合。
    object.__setattr__(spec, "nodes", {"n": new_node})
    assert compiled.invoke({"v": 1})["which"] == "old"

    manager = PluginManager(tmp_path / "home")
    plugin_dir = _write_plugin(tmp_path / "iso", name="iso", tag="v1")
    manager.enable("iso", plugin_dir)
    graph = _build_echo_compiled(manager)
    manager.disable("iso")
    assert graph.invoke({"text": "x"})["echo"] == "x:v1"


def test_module_globals_isolated_across_generations(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugin_dir = tmp_path / "globals"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.py").write_text(
        "from loop_graph_core.plugins import Plugin, plugin_node\n"
        "TAG = 'v1'\n\n"
        "@plugin_node('echo')\n"
        "def build(node):\n"
        "    return lambda state: {'echo': TAG}\n\n"
        "PLUGIN = Plugin(name='globals', version='0.1.0')\n",
        encoding="utf-8",
    )
    manager = PluginManager(home)
    manager.enable("globals", plugin_dir)
    old_graph = _build_echo_compiled(manager)
    assert old_graph.invoke({})["echo"] == "v1"

    (plugin_dir / "plugin.py").write_text(
        "from loop_graph_core.plugins import Plugin, plugin_node\n"
        "TAG = 'v2'\n\n"
        "@plugin_node('echo')\n"
        "def build(node):\n"
        "    return lambda state: {'echo': TAG}\n\n"
        "PLUGIN = Plugin(name='globals', version='0.2.0')\n",
        encoding="utf-8",
    )
    _pin_current_content(home, "globals", plugin_dir)
    manager.reload("globals")
    new_graph = _build_echo_compiled(manager)
    assert new_graph.invoke({})["echo"] == "v2"
    assert old_graph.invoke({})["echo"] == "v1"


def test_node_registry_snapshot_immutable_and_registry_semantics_regression() -> None:
    def factory(node: Any) -> Any:
        return lambda state: {}

    def other_factory(node: Any) -> Any:
        return lambda state: {}

    registry = NodeRegistry()
    registry.register("a", factory)
    snapshot = registry.snapshot()
    assert isinstance(snapshot, NodeRegistrySnapshot)
    assert snapshot.types() == ("a",)
    assert snapshot.resolve("a") is factory
    with pytest.raises(TypeError):
        snapshot._factories["b"] = other_factory  # type: ignore[index]
    with pytest.raises(DagError):
        snapshot.resolve("b")

    registry.register("b", other_factory)
    assert snapshot.types() == ("a",)  # 旧快照不随后续注册变化
    with pytest.raises(DagError, match="已注册"):
        registry.register("a", other_factory)
    with pytest.raises(DagError, match="未知节点类型"):
        registry.resolve("missing")


# --- watch -------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"interval": 0.0},
        {"interval": 60.1},
        {"duration": 0.0},
        {"duration": 3600.1},
        {"interval": "bad"},
        {"interval": True},
    ],
)
def test_watch_bounds_raise_usage(tmp_path: Path, kwargs: dict[str, Any]) -> None:
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginError) as excinfo:
        manager.watch(**kwargs)
    assert excinfo.value.code == "USAGE"


def test_watch_applies_disk_disable_and_emits_done(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugin_dir = _write_plugin(tmp_path / "watched", name="watched", tag="v1")
    host = PluginManager(home)
    cli = PluginManager(home)
    host.enable("watched", plugin_dir)
    cli.disable("watched")

    events = list(host.watch(interval=0.1, duration=0.1))
    kinds = [event.event for event in events]
    assert "disabled" in kinds
    assert kinds[-1] == "done"
    assert events[-1].ok is True
    assert events[-1].count == len(events) - 1
    assert events[-1].duration is not None and events[-1].duration >= 0.0
    assert [event.seq for event in events] == list(range(1, len(events) + 1))
    assert all(event.source == "manager" for event in events)
    assert all(event.ts.endswith("Z") for event in events)
    disabled_event = next(event for event in events if event.event == "disabled")
    assert disabled_event.plugin == "watched"
    assert disabled_event.state == "disabled"
    assert host.status("watched").state == "disabled"


def test_watch_emits_loaded_and_enabled_for_new_disk_entry(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugin_dir = _write_plugin(tmp_path / "newplug", name="newplug", tag="v1")
    cli = PluginManager(home)
    cli.enable("newplug", plugin_dir)
    host = PluginManager(home)

    events = list(host.watch(interval=0.1, duration=0.1))
    kinds = [event.event for event in events]
    assert "loaded" in kinds
    assert "enabled" in kinds
    assert kinds.index("loaded") < kinds.index("enabled")
    assert kinds[-1] == "done"
    assert events[-1].ok is True
    assert "echo" in host.compose_registry().types()


def test_watch_fatal_allowlist_error_terminates_with_done_false(tmp_path: Path) -> None:
    home = tmp_path / "home"
    allowlist = _allowlist_file(home)
    allowlist.parent.mkdir(parents=True, exist_ok=True)
    allowlist.write_text("{not json", encoding="utf-8")
    manager = PluginManager(home)
    events = list(manager.watch(interval=0.1, duration=0.3))
    assert events[0].event == "sync_error"
    assert events[0].code == "VALIDATION"
    assert events[-1].event == "done"
    assert events[-1].ok is False
    assert events[-1].reason == "VALIDATION"


def test_watch_single_plugin_failure_continues_to_done_ok(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugin_dir = _write_plugin(tmp_path / "bad-sync", name="bad-sync", tag="v1")
    manager = PluginManager(home)
    manager.enable("bad-sync", plugin_dir)
    _write_plugin(plugin_dir, name="bad-sync", tag="v2", api_version="2")
    _pin_current_content(home, "bad-sync", plugin_dir)

    events = list(manager.watch(interval=0.1, duration=0.15))
    errors = [event for event in events if event.event == "sync_error"]
    assert len(errors) == 1
    assert errors[0].plugin == "bad-sync"
    assert errors[0].code == "API_VERSION"
    assert events[-1].event == "done"
    assert events[-1].ok is True


def test_watch_hash_drift_is_fatal_integrity(tmp_path: Path) -> None:
    home = tmp_path / "home"
    plugin_dir = _write_plugin(tmp_path / "drift-sync", name="drift-sync", tag="v1")
    manager = PluginManager(home)
    manager.enable("drift-sync", plugin_dir)
    _write_plugin(plugin_dir, name="drift-sync", tag="v2")

    events = list(manager.watch(interval=0.1, duration=0.3))
    assert events[0].event == "sync_error"
    assert events[0].code == "INTEGRITY"
    assert events[-1].event == "done"
    assert events[-1].ok is False
    assert events[-1].reason == "INTEGRITY"


def test_unknown_plugin_status_raises_not_found(tmp_path: Path) -> None:
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginNotFoundError) as excinfo:
        manager.status("missing")
    assert excinfo.value.code == "NOT_FOUND"


def test_plugin_status_is_frozen_and_default_fields(tmp_path: Path) -> None:
    status = PluginStatus(name="p", state="disabled", enabled=False)
    assert status.path is None
    assert status.state_version == 0
    with pytest.raises(AttributeError):
        status.name = "changed"  # type: ignore[misc]


# --- 迭代 35 终检修复回归 ---------------------------------------------------


def test_manifest_permissions_omitted_in_plugin_rejected_statically(tmp_path: Path) -> None:
    """manifest 声明非空 permissions 而 Plugin(...) 省略该参数时静态即拒绝（动态默认空）。"""
    manager = PluginManager(tmp_path / "home")
    omitted = _write_plugin(
        tmp_path / "perm-omitted",
        name="perm-omitted",
        manifest='permissions = ["net"]\n',
    )
    with pytest.raises(PluginValidationError) as excinfo:
        manager.inspect_path(omitted)
    assert excinfo.value.code == "VALIDATION"
    with pytest.raises(PluginValidationError) as excinfo2:
        manager.validate_path(omitted)
    assert excinfo2.value.code == "VALIDATION"

    empty_manifest = _write_plugin(
        tmp_path / "perm-empty-omitted",
        name="perm-empty-omitted",
        manifest="permissions = []\n",
    )
    assert manager.inspect_path(empty_manifest).permissions == ()
    assert manager.validate_path(empty_manifest).permissions == ()
    no_manifest = _write_plugin(tmp_path / "perm-none-omitted", name="perm-none-omitted")
    assert manager.inspect_path(no_manifest).permissions == ()


@pytest.mark.parametrize(
    ("manifest_text", "manifest_code"),
    [
        ('api_version = "2"\n', "API_VERSION"),
        ("not = [toml\n", "VALIDATION"),
    ],
)
@pytest.mark.parametrize("operation", ["enable", "reload", "sync"])
@pytest.mark.parametrize("pin_current", [False, True])
def test_management_paths_hash_precedes_manifest_errors(
    tmp_path: Path,
    operation: str,
    pin_current: bool,
    manifest_text: str,
    manifest_code: str,
) -> None:
    """漂移且 manifest 非法时先报 INTEGRITY；哈希匹配时按根因报 VALIDATION/API_VERSION。"""
    home = tmp_path / "home"
    name = f"hash-first-{operation}-{pin_current}-{manifest_code.lower()}"
    plugin_dir = _write_plugin(tmp_path / "plugin", name=name, tag="v1")
    manager = PluginManager(home)
    manager.enable(name, plugin_dir)

    _write_plugin(plugin_dir, name=name, tag="v2", manifest=manifest_text)
    if pin_current:
        _pin_current_content(home, name, plugin_dir)
    expected = manifest_code if pin_current else "INTEGRITY"

    if operation == "enable":
        with pytest.raises(PluginError) as excinfo:
            manager.enable(name, plugin_dir)
        assert excinfo.value.code == expected
    elif operation == "reload":
        with pytest.raises(PluginError) as excinfo:
            manager.reload(name)
        assert excinfo.value.code == expected
        status = manager.status(name)
        assert status.state == "rolled_back"
        assert status.active_sha256 is not None
        assert status.last_error_code == expected
    else:
        result = manager.sync_from_disk()
        assert len(result.failures) == 1
        assert result.failures[0].plugin == name
        assert result.failures[0].code == expected
        status = manager.status(name)
        assert status.state == "rolled_back"
        assert status.active_sha256 is not None
        assert status.last_error_code == expected


def test_allowlist_lock_rejects_symlink_lock_dir(tmp_path: Path) -> None:
    home = tmp_path / "home"
    lock_dir = home / HOME_SUBDIR / "plugins"
    lock_dir.parent.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "target"
    target.mkdir()
    _symlink_or_skip(target, lock_dir, directory=True)
    manager = PluginManager(home)
    with pytest.raises(PluginPathError) as excinfo, manager.allowlist_lock():
        pass
    assert excinfo.value.code == "PATH_ESCAPE"


def test_allowlist_lock_blocks_other_process_cli_disable(tmp_path: Path) -> None:
    """跨进程锁：持有 allowlist_lock 时另一进程的 CLI-style disable 阻塞到释放。"""
    home = tmp_path / "home"
    name = "locked-plugin"
    other_path = str(tmp_path / "somewhere")
    _rewrite_allowlist(home, {name: {"path": other_path, "sha256": "a" * 64}})
    manager = PluginManager(home)
    marker = tmp_path / "child-started"
    script = (
        "from pathlib import Path\n"
        "from loop_graph_core.plugins import PluginManager\n"
        f"Path({str(marker)!r}).write_text('started', encoding='utf-8')\n"
        f"PluginManager(Path({str(home)!r})).disable({name!r})\n"
        "print('DISABLED', flush=True)\n"
    )
    env = os.environ.copy()
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = src_dir if not existing else os.pathsep.join([src_dir, existing])
    proc: subprocess.Popen[str] | None = None
    try:
        with manager.allowlist_lock():
            lock_path = home.resolve() / HOME_SUBDIR / "plugins" / ".lock"
            assert lock_path.exists()
            proc = subprocess.Popen(
                [sys.executable, "-c", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            deadline = time.monotonic() + 10.0
            while not marker.exists():
                if proc.poll() is not None:
                    out, err = proc.communicate()
                    pytest.fail(f"child exited early rc={proc.returncode}: {out} {err}")
                assert time.monotonic() < deadline, "child did not reach lock attempt"
                time.sleep(0.02)
            time.sleep(0.4)
            assert proc.poll() is None
            assert name in manager._read_allowlist()
        assert proc is not None
        out, err = proc.communicate(timeout=10)
        assert proc.returncode == 0, err
        assert "DISABLED" in out
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert name not in manager._read_allowlist()


def test_sync_final_check_and_commit_serialized_with_other_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """最终检查后暂停在提交前：另一 manager 的 disable 阻塞在跨进程锁，释放后才移除。"""
    home = tmp_path / "home"
    name = "sync-lock"
    plugin_dir = _write_plugin(tmp_path / "plugin", name=name, tag="v1")
    host = PluginManager(home)
    cli = PluginManager(home)
    host.enable(name, plugin_dir)
    _write_plugin(plugin_dir, name=name, tag="v2")
    _pin_current_content(home, name, plugin_dir)

    manager_module = importlib.import_module("loop_graph_core.plugins.manager")
    entered = threading.Event()
    release = threading.Event()
    state = {"armed": False, "calls": 0, "tid": 0}
    original_now = manager_module._utc_now

    def hooked_now() -> str:
        if state["armed"] and threading.get_ident() == state["tid"]:
            state["calls"] += 1
            if state["calls"] == 2:
                entered.set()
                assert release.wait(timeout=5)
        return original_now()

    monkeypatch.setattr(manager_module, "_utc_now", hooked_now)

    sync_outcome: dict[str, Any] = {}
    cli_outcome: dict[str, Any] = {}

    def run_sync() -> None:
        state["tid"] = threading.get_ident()
        try:
            sync_outcome["result"] = host.sync_from_disk()
        except BaseException as exc:  # noqa: BLE001
            sync_outcome["err"] = exc

    def run_disable() -> None:
        try:
            cli_outcome["status"] = cli.disable(name)
        except BaseException as exc:  # noqa: BLE001
            cli_outcome["err"] = exc

    state["armed"] = True
    sync_thread = threading.Thread(target=run_sync)
    sync_thread.start()
    assert entered.wait(timeout=5)
    cli_thread = threading.Thread(target=run_disable)
    cli_thread.start()
    time.sleep(0.3)
    assert cli_thread.is_alive()
    assert name in host._read_allowlist()
    release.set()
    sync_thread.join(timeout=5)
    cli_thread.join(timeout=5)
    assert not sync_thread.is_alive()
    assert not cli_thread.is_alive()
    assert "err" not in sync_outcome
    assert "err" not in cli_outcome
    assert sync_outcome["result"].failures == ()
    assert name not in host._read_allowlist()

    second = host.sync_from_disk()
    assert name in second.applied
    status = host.status(name)
    assert status.state == "disabled"
    assert status.active_sha256 is None
    assert host.compose_registry().types() == ()


def test_sync_does_not_disable_record_when_other_manager_enables_during_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """反向缺口：快照缺少条目，外部 manager 在快照读取后写回条目，宿主不得提交停用。"""
    home = tmp_path / "home"
    name = "reverse-race"
    plugin_dir = _write_plugin(tmp_path / "plugin", name=name, tag="v1")
    host = PluginManager(home)
    host.enable(name, plugin_dir)
    _rewrite_allowlist(home, {})

    original_read = host._read_allowlist
    snapshot_read = threading.Event()
    release_sync = threading.Event()
    blocked = {"done": False}
    sync_tid: dict[str, int] = {}

    def hooked_read() -> dict[str, Any]:
        result = original_read()
        if not blocked["done"] and threading.get_ident() == sync_tid.get("id"):
            blocked["done"] = True
            snapshot_read.set()
            assert release_sync.wait(timeout=5)
        return result

    monkeypatch.setattr(host, "_read_allowlist", hooked_read)
    outcome: dict[str, Any] = {}

    def run_sync() -> None:
        sync_tid["id"] = threading.get_ident()
        try:
            outcome["result"] = host.sync_from_disk()
        except BaseException as exc:  # noqa: BLE001
            outcome["err"] = exc

    thread = threading.Thread(target=run_sync)
    thread.start()
    assert snapshot_read.wait(timeout=5)
    # 与跨进程锁一致：不在这里调用会阻塞的 other.enable，直接用磁盘写入模拟外部恢复条目。
    _pin_current_content(home, name, plugin_dir)
    release_sync.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert "err" not in outcome
    status = host.status(name)
    assert status.state == "enabled"
    assert status.active_sha256 is not None
    assert name in host._read_allowlist()


def test_reload_abandoned_when_external_disable_removes_allowlist_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """reload 加载期间外部 CLI 移除 allowlist：不提交新代际，直接落 disabled。"""
    bridge = _install_bridge(monkeypatch)
    home = tmp_path / "home"
    name = "reload-race"
    plugin_dir = _write_plugin(tmp_path / "plugin", name=name, tag="v1")
    manager = PluginManager(home)
    manager.enable(name, plugin_dir)
    (plugin_dir / "plugin.py").write_text(
        "import plugin_test_bridge as bridge\n"
        "from loop_graph_core.plugins import Plugin, plugin_node\n"
        "bridge.ENTERED.set()\n"
        "bridge.RELEASE.wait(timeout=5)\n\n"
        "@plugin_node('echo')\n"
        "def build(node):\n"
        "    return lambda state: {'echo': 'v2'}\n\n"
        f"PLUGIN = Plugin(name={name!r}, version='0.2.0')\n",
        encoding="utf-8",
    )
    _pin_current_content(home, name, plugin_dir)
    outcome: dict[str, Any] = {}

    def do_reload() -> None:
        try:
            outcome["status"] = manager.reload(name)
        except BaseException as exc:  # noqa: BLE001
            outcome["err"] = exc

    worker = threading.Thread(target=do_reload)
    worker.start()
    assert bridge.ENTERED.wait(timeout=5)  # type: ignore[attr-defined]
    other = PluginManager(home)
    other.disable(name)
    bridge.RELEASE.set()  # type: ignore[attr-defined]
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert isinstance(outcome.get("err"), PluginSupersededError)
    assert outcome["err"].code == "SUPERSEDED"
    status = manager.status(name)
    assert status.state == "disabled"
    assert status.enabled is False
    assert status.active_sha256 is None
    assert name not in manager._read_allowlist()
    assert manager.compose_registry().types() == ()

def test_static_plugin_call_rejects_kwargs_expansion(tmp_path: Path) -> None:
    """PLUGIN 声明不允许 **kwargs 展开，避免静态权限/版本检查被绕过。"""
    manager = PluginManager(tmp_path / "home")
    directory = tmp_path / "perm-kwargs"
    directory.mkdir(parents=True)
    (directory / "plugin.py").write_text(
        "from loop_graph_core.plugins import Plugin\n"
        "def echo(state):\n"
        "    return {'echo': 1}\n"
        "kw = {'permissions': ['net']}\n"
        "PLUGIN = Plugin(name='perm-kwargs', version='0.1.0', api_version='1', nodes={'echo': echo}, **kw)\n",
        encoding="utf-8",
    )
    (directory / "plugin.toml").write_text('permissions = []\n', encoding="utf-8")
    with pytest.raises(PluginValidationError, match=r"\*\*kwargs") as excinfo:
        manager.inspect_path(directory)
    assert excinfo.value.code == "VALIDATION"
