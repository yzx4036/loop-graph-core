"""声明式节点插件与通用 loader 抽象测试（#78 / #77 / #76）。

覆盖：

- loader registry / 格式检测 / 协议与 Python loader 回归；
- 声明式 YAML / JSON manifest + 可选模板文件（template / prompt / map / if）；
- 全生命周期（inspect / validate / enable / reload / sync / disable）与旧图保留；
- CLI 对声明式包生效（inspect / validate / enable / status / list / test / reload / disable）；
- 路径安全、TOCTOU / 哈希漂移、旧 allowlist 兼容与恶意表达式/未知 kind 拒绝。
"""

from __future__ import annotations

import hashlib
import json
import os
import types
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from loop_graph_core.graph import DagSpec, build_graph, compile_graph
from loop_graph_core.plugins import (
    PLUGIN_FORMAT_DECLARATIVE,
    PLUGIN_FORMAT_PYTHON,
    DeclarativePluginLoader,
    LoadedPlugin,
    PluginApiVersionError,
    PluginDisabledError,
    PluginGeneration,
    PluginInfo,
    PluginIntegrityError,
    PluginLoader,
    PluginManager,
    PluginNotFoundError,
    PluginPathError,
    PluginValidationError,
    PythonPluginLoader,
    cli,
    default_loaders,
    detect_loader,
    detect_plugin_format,
    loader_for_format,
)
from loop_graph_core.plugins import declarative as declarative_module
from loop_graph_core.plugins.declarative import (
    DECLARATIVE_MAX_MANIFEST_BYTES,
    DECLARATIVE_MAX_NESTING_DEPTH,
    DECLARATIVE_MAX_NODES,
    DECLARATIVE_MAX_REFERENCED_FILES,
    DECLARATIVE_MAX_TEMPLATE_BYTES,
    DECLARATIVE_MAX_YAML_LINES,
)
from loop_graph_core.plugins.manifest import PinnedPlugin, inspect_pinned, read_pinned_raw

HOME_SUBDIR = ".loop-graph-core"
ALLOWLIST_NAME = "plugins.json"


# --- 测试工具 ----------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_plugin_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOOP_PLUGIN_PATHS", raising=False)


def _adr_sha256(files: Mapping[str, bytes]) -> str:
    digest = hashlib.sha256()
    for rel in sorted(files, key=lambda item: item.encode("utf-8")):
        rel_bytes = rel.encode("utf-8")
        content = files[rel]
        digest.update(len(rel_bytes).to_bytes(4, "big"))
        digest.update(rel_bytes)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _decl_sha(directory: Path) -> str:
    manifest = directory / "plugin.yaml"
    if not manifest.is_file():
        manifest = directory / "plugin.json"
    files: dict[str, bytes] = {manifest.name: manifest.read_bytes()}
    for name in ("prompt.md", "tpl.md"):
        candidate = directory / name
        if candidate.is_file():
            files[name] = candidate.read_bytes()
    return _adr_sha256(files)


def _write_decl(
    directory: Path,
    *,
    name: str = "decl-demo",
    version: str = "0.1.0",
    format: str = "yaml",
    nodes: list[dict[str, Any]] | None = None,
    template_files: dict[str, str] | None = None,
    extra: dict[str, Any] | None = None,
    raw_manifest: str | None = None,
    api_version: str = "1",
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    if raw_manifest is not None:
        leaf = "plugin.json" if format == "json" else "plugin.yaml"
        (directory / leaf).write_text(raw_manifest, encoding="utf-8")
        return directory
    if nodes is None:
        nodes = [
            {
                "name": "greet",
                "kind": "template",
                "template": "Hello, {{user.name}}!",
                "output": "greeting",
            }
        ]
    data: dict[str, Any] = {
        "name": name,
        "version": version,
        "api_version": api_version,
        "extension_points": ["node_factory"],
        "nodes": nodes,
    }
    if extra:
        data.update(extra)
    for rel, content in (template_files or {}).items():
        target = directory / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    if format == "json":
        (directory / "plugin.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    else:
        (directory / "plugin.yaml").write_text(
            _dump_yaml(data), encoding="utf-8", newline="\n"
        )
    return directory


def _scalar_yaml(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def _dump_yaml(value: Any, indent: int = 0) -> str:
    pad = " " * indent
    lines: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(item, (Mapping, list)):
                lines.append(f"{pad}{key}:")
                lines.append(_dump_yaml(item, indent + 2))
            else:
                lines.append(f"{pad}{key}: {_scalar_yaml(item)}")
        return "\n".join(lines) + "\n"
    if isinstance(value, list):
        for item in value:
            if isinstance(item, Mapping):
                first = True
                for key, sub in item.items():
                    prefix = f"{pad}- " if first else f"{pad}  "
                    first = False
                    if isinstance(sub, (Mapping, list)):
                        lines.append(f"{prefix}{key}:")
                        lines.append(_dump_yaml(sub, indent + 4))
                    else:
                        lines.append(f"{prefix}{key}: {_scalar_yaml(sub)}")
            else:
                lines.append(f"{pad}- {_scalar_yaml(item)}")
        return "\n".join(lines) + "\n"
    return f"{pad}{_scalar_yaml(value)}\n"


def _allowlist_file(home: Path) -> Path:
    return home / HOME_SUBDIR / ALLOWLIST_NAME


def _write_allowlist(home: Path, entries: dict[str, dict[str, str]]) -> None:
    path = _allowlist_file(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "enabled": entries}, ensure_ascii=False),
        encoding="utf-8",
    )


def _pin_decl(home: Path, name: str, directory: Path) -> str:
    sha = _decl_sha(directory)
    path = _allowlist_file(home)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["enabled"][name] = {"path": str(directory.resolve()), "sha256": sha}
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return sha


def _compile(manager: PluginManager, dag_dict: Mapping[str, Any]):
    snapshot = manager.compose_registry()
    dag = DagSpec.from_dict(dag_dict)
    return compile_graph(build_graph(dag, snapshot), max_steps=20, engine="minigraph")


def _single_dag(node_type: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "entry": "n1",
        "nodes": [{"id": "n1", "type": node_type}],
    }


def _symlink_or_skip(source: Path, target: Path, *, directory: bool = False) -> None:
    try:
        os.symlink(source, target, target_is_directory=directory)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"当前环境无法创建符号链接：{exc}")


def _run_json(
    capsys: pytest.CaptureFixture[str], argv: list[str]
) -> tuple[int, dict[str, Any]]:
    rc = cli.main(argv)
    captured = capsys.readouterr()
    assert captured.err == "", f"stderr 必须为空：{captured.err!r}"
    payload = json.loads(captured.out)
    assert isinstance(payload, dict)
    return rc, payload


# --- loader 抽象 -------------------------------------------------------------


def test_default_loaders_registry_and_detection(tmp_path: Path) -> None:
    loaders = default_loaders()
    assert [loader.format_id for loader in loaders] == [
        PLUGIN_FORMAT_PYTHON,
        PLUGIN_FORMAT_DECLARATIVE,
    ]
    assert isinstance(loaders[0], PythonPluginLoader)
    assert isinstance(loaders[1], DeclarativePluginLoader)
    assert isinstance(loaders[0], PluginLoader)
    assert isinstance(loaders[1], PluginLoader)
    assert isinstance(loader_for_format("python"), PythonPluginLoader)
    assert isinstance(loader_for_format("declarative"), DeclarativePluginLoader)
    with pytest.raises(PluginValidationError):
        loader_for_format("unknown")

    py_dir = tmp_path / "py"
    py_dir.mkdir()
    (py_dir / "plugin.py").write_text(
        "from loop_graph_core.plugins import Plugin\n"
        "PLUGIN = Plugin(name='py', version='0.1.0')\n",
        encoding="utf-8",
    )
    decl_dir = _write_decl(tmp_path / "decl")
    assert detect_plugin_format(py_dir) == PLUGIN_FORMAT_PYTHON
    assert detect_plugin_format(py_dir / "plugin.py") == PLUGIN_FORMAT_PYTHON
    assert detect_plugin_format(decl_dir) == PLUGIN_FORMAT_DECLARATIVE
    assert detect_plugin_format(decl_dir / "plugin.yaml") == PLUGIN_FORMAT_DECLARATIVE
    assert isinstance(detect_loader(py_dir), PythonPluginLoader)
    assert isinstance(detect_loader(decl_dir), DeclarativePluginLoader)
    assert PythonPluginLoader().can_load(py_dir) is True
    assert PythonPluginLoader().can_load(decl_dir) is False
    assert DeclarativePluginLoader().can_load(decl_dir) is True

    mixed = tmp_path / "mixed"
    mixed.mkdir()
    (mixed / "plugin.py").write_text("x = 1\n", encoding="utf-8")
    (mixed / "plugin.yaml").write_text("name: x\n", encoding="utf-8")
    with pytest.raises(PluginValidationError) as excinfo:
        detect_plugin_format(mixed)
    assert excinfo.value.code == "VALIDATION"


def test_python_loader_regression_marks_format_and_keeps_contract(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "py-plugin"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.py").write_text(
        "from loop_graph_core.plugins import Plugin, plugin_node\n"
        "@plugin_node('echo')\n"
        "def build(node):\n"
        "    return lambda state: {'echo': state.get('text', '') + ':v1'}\n"
        "PLUGIN = Plugin(name='py-plugin', version='0.1.0', api_version='1')\n",
        encoding="utf-8",
    )
    manager = PluginManager(tmp_path / "home")
    raw = read_pinned_raw(plugin_dir)
    assert raw.format == PLUGIN_FORMAT_PYTHON
    assert raw.entry_file == "plugin.py"
    assert set(raw.files) == {"plugin.py"}
    info = inspect_pinned(raw)
    assert info.format == PLUGIN_FORMAT_PYTHON
    assert info.entry == "plugin.py"
    assert manager.inspect_path(plugin_dir).format == PLUGIN_FORMAT_PYTHON
    manager.enable("py-plugin", plugin_dir)
    compiled = _compile(manager, _single_dag("echo"))
    assert compiled.invoke({"text": "hi"})["echo"] == "hi:v1"


# --- 声明式节点插件全 kind 生命周期 ------------------------------------------


@pytest.mark.parametrize("manifest_format", ["yaml", "json"])
def test_declarative_all_kinds_lifecycle(tmp_path: Path, manifest_format: str) -> None:
    if manifest_format == "yaml":
        nodes: list[dict[str, Any]] = [
            {
                "name": "greet",
                "kind": "template",
                "template": "Hello, {{user.name}}!",
                "output": "greeting",
            },
            {
                "name": "make_prompt",
                "kind": "prompt",
                "template_file": "prompt.md",
                "output": "prompt",
                "role": "system",
                "messages_output": "messages",
            },
            {
                "name": "copy_fields",
                "kind": "map",
                "mapping": {"copied": "user.name", "absent": "no.such"},
            },
            {
                "name": "route",
                "kind": "if",
                "condition": {
                    "op": "and",
                    "args": [
                        {"op": "==", "path": "user.tier", "value": "gold"},
                        {"op": "exists", "path": "user.name"},
                    ],
                },
                "output": "tier_route",
                "then": "vip",
                "else": "normal",
            },
            {
                "name": "flag",
                "kind": "if",
                "condition": {
                    "op": "in",
                    "path": "user.tier",
                    "values": ["gold", "silver"],
                },
                "output": "is_premium",
            },
        ]
        files = {"prompt.md": "Role {{user.tier}} for {{user.name}}"}
    else:
        nodes = [
            {
                "name": "greet",
                "kind": "template",
                "template": "Hello, {{user.name}}!",
                "output": "greeting",
            },
            {
                "name": "make_prompt",
                "kind": "prompt",
                "template": "Prompt {{user.name}}",
                "messages_output": "messages",
            },
            {
                "name": "copy_fields",
                "kind": "map",
                "mapping": {"copied": "user.name"},
            },
            {
                "name": "route",
                "kind": "if",
                "condition": {"op": "==", "path": "user.tier", "value": "gold"},
                "output": "tier_route",
                "then": "vip",
                "else": "normal",
            },
        ]
        files = {}
    plugin_dir = _write_decl(
        tmp_path / f"decl-{manifest_format}",
        name="decl-demo",
        format=manifest_format,
        nodes=nodes,
        template_files=files,
    )
    home = tmp_path / "home"
    manager = PluginManager(home)

    info = manager.inspect_path(plugin_dir)
    assert info.name == "decl-demo"
    assert info.version == "0.1.0"
    assert info.api_version == "1"
    assert info.dynamic_validated is False
    assert info.format == PLUGIN_FORMAT_DECLARATIVE
    assert info.entry == f"plugin.{manifest_format}"
    assert set(info.node_names) == {node["name"] for node in nodes}

    validated = manager.validate_path(plugin_dir)
    assert validated.dynamic_validated is True
    assert validated.format == PLUGIN_FORMAT_DECLARATIVE

    status = manager.enable("decl-demo", plugin_dir)
    assert status.state == "enabled"
    assert status.sha256 == _decl_sha(plugin_dir)
    allow = json.loads(_allowlist_file(home).read_text(encoding="utf-8"))
    assert allow["enabled"]["decl-demo"]["sha256"] == status.sha256
    assert allow["enabled"]["decl-demo"]["format"] == PLUGIN_FORMAT_DECLARATIVE

    dag_nodes: list[dict[str, Any]] = []
    edges: list[list[str]] = []
    for index, node in enumerate(nodes):
        node_id = f"n{index}"
        dag_nodes.append({"id": node_id, "type": node["name"]})
        if index > 0:
            edges.append([f"n{index - 1}", node_id])
    compiled = _compile(
        manager,
        {"schema_version": 1, "entry": "n0", "nodes": dag_nodes, "edges": edges},
    )
    output = compiled.invoke({"user": {"name": "Ann", "tier": "gold"}})
    assert output["greeting"] == "Hello, Ann!"
    assert output["copied"] == "Ann"
    assert output["tier_route"] == "vip"
    if manifest_format == "yaml":
        assert output["prompt"] == "Role gold for Ann"
        assert output["messages"] == [{"role": "system", "content": "Role gold for Ann"}]
        assert output["absent"] is None
        assert output["is_premium"] is True
    else:
        assert output["prompt"] == "Prompt Ann"
        assert output["messages"] == [{"role": "user", "content": "Prompt Ann"}]


def test_declarative_inline_defaults_and_template_and_prompt_outputs(tmp_path: Path) -> None:
    plugin_dir = _write_decl(
        tmp_path / "defaults",
        name="defaults",
        nodes=[
            {"name": "tpl", "kind": "template", "template": "[{{a.b}}]"},
            {"name": "pr", "kind": "prompt", "template": "P:{{a.b}}"},
            {
                "name": "cond_bool",
                "kind": "if",
                "condition": {"op": "!=", "path": "a.b", "value": "x"},
            },
        ],
    )
    manager = PluginManager(tmp_path / "home")
    manager.enable("defaults", plugin_dir)
    compiled = _compile(manager, _single_dag("tpl"))
    assert compiled.invoke({"a": {"b": "V"}})["text"] == "[V]"
    compiled = _compile(manager, _single_dag("pr"))
    assert compiled.invoke({"a": {"b": "V"}})["prompt"] == "P:V"
    compiled = _compile(manager, _single_dag("cond_bool"))
    assert compiled.invoke({"a": {"b": "V"}})["result"] is True
    assert compiled.invoke({"a": {"b": "x"}})["result"] is False
    assert compiled.invoke({})["result"] is True


def test_declarative_template_file_hash_drift_and_hot_swap(tmp_path: Path) -> None:
    plugin_dir = _write_decl(
        tmp_path / "decl-drift",
        name="decl-drift",
        nodes=[
            {
                "name": "make_prompt",
                "kind": "prompt",
                "template_file": "prompt.md",
                "output": "prompt",
            }
        ],
        template_files={"prompt.md": "v1 {{name}}"},
    )
    home = tmp_path / "home"
    manager = PluginManager(home)
    status = manager.enable("decl-drift", plugin_dir)
    expected_v1 = _adr_sha256(
        {
            "plugin.yaml": (plugin_dir / "plugin.yaml").read_bytes(),
            "prompt.md": (plugin_dir / "prompt.md").read_bytes(),
        }
    )
    assert status.sha256 == expected_v1
    old_graph = _compile(manager, _single_dag("make_prompt"))
    assert old_graph.invoke({"name": "A"})["prompt"] == "v1 A"

    # 只改被引用的模板文件：哈希必须变化 -> 未 refresh 的 reload 报 INTEGRITY。
    (plugin_dir / "prompt.md").write_text("v2 {{name}}", encoding="utf-8", newline="\n")
    expected_v2 = _adr_sha256(
        {
            "plugin.yaml": (plugin_dir / "plugin.yaml").read_bytes(),
            "prompt.md": (plugin_dir / "prompt.md").read_bytes(),
        }
    )
    assert expected_v2 != expected_v1
    with pytest.raises(PluginIntegrityError) as excinfo:
        manager.reload("decl-drift")
    assert excinfo.value.code == "INTEGRITY"
    assert old_graph.invoke({"name": "A"})["prompt"] == "v1 A"

    # 显式 refresh 重新固化 allowlist 哈希后 reload：旧图保持 v1，新图 v2。
    manager.enable("decl-drift", plugin_dir, refresh=True)
    reloaded = manager.reload("decl-drift")
    assert reloaded.sha256 == expected_v2
    assert reloaded.active_sha256 == expected_v2
    new_graph = _compile(manager, _single_dag("make_prompt"))
    assert old_graph.invoke({"name": "A"})["prompt"] == "v1 A"
    assert new_graph.invoke({"name": "A"})["prompt"] == "v2 A"

    # disable：旧图保留，新构图 resolve 抛 DISABLED。
    manager.disable("decl-drift")
    assert old_graph.invoke({"name": "A"})["prompt"] == "v1 A"
    assert new_graph.invoke({"name": "A"})["prompt"] == "v2 A"
    with pytest.raises(PluginDisabledError):
        manager.compose_registry().resolve("make_prompt")


def test_declarative_sync_from_disk_with_old_allowlist_shape(tmp_path: Path) -> None:
    plugin_dir = _write_decl(
        tmp_path / "decl-sync",
        name="decl-sync",
        nodes=[{"name": "tpl", "kind": "template", "template": "v1"}],
    )
    home = tmp_path / "home"
    # 旧格式 allowlist（只有 path/sha256，无 format 字段）必须兼容加载声明式插件。
    sha_v1 = _decl_sha(plugin_dir)
    _write_allowlist(
        home, {"decl-sync": {"path": str(plugin_dir.resolve()), "sha256": sha_v1}}
    )
    host = PluginManager(home)
    sync_result = host.sync_from_disk()
    assert sync_result.applied == ("decl-sync",)
    assert sync_result.failures == ()
    old_graph = _compile(host, _single_dag("tpl"))
    assert old_graph.invoke({})["text"] == "v1"

    (plugin_dir / "plugin.yaml").write_text(
        "name: decl-sync\nversion: 0.2.0\napi_version: \"1\"\n"
        "extension_points: [node_factory]\nnodes:\n"
        "  - name: tpl\n    kind: template\n    template: v2\n",
        encoding="utf-8",
        newline="\n",
    )
    _pin_decl(home, "decl-sync", plugin_dir)
    second = host.sync_from_disk()
    assert second.applied == ("decl-sync",)
    new_graph = _compile(host, _single_dag("tpl"))
    assert old_graph.invoke({})["text"] == "v1"
    assert new_graph.invoke({})["text"] == "v2"

    # allowlist 可选 format 字段：合法值可读取，非法类型 VALIDATION。
    allow_path = _allowlist_file(home)
    data = json.loads(allow_path.read_text(encoding="utf-8"))
    data["enabled"]["decl-sync"]["format"] = "declarative"
    allow_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    assert host._read_allowlist()["decl-sync"].format == "declarative"
    data["enabled"]["decl-sync"]["format"] = 123
    allow_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(PluginValidationError) as excinfo:
        host._read_allowlist()
    assert excinfo.value.code == "VALIDATION"


# --- CLI 生效 ----------------------------------------------------------------


def test_declarative_cli_full_lifecycle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    plugin_dir = _write_decl(
        tmp_path / "decl-cli",
        name="decl-cli",
        nodes=[
            {
                "name": "make_prompt",
                "kind": "prompt",
                "template_file": "prompt.md",
                "output": "prompt",
            }
        ],
        template_files={"prompt.md": "hi {{name}}"},
    )
    pinned = _decl_sha(plugin_dir)

    rc, inspected = _run_json(capsys, ["--json", "inspect", str(plugin_dir)])
    assert rc == 0
    assert inspected["plugin"] == "decl-cli"
    assert inspected["info"]["format"] == "declarative"
    assert inspected["info"]["entry"] == "plugin.yaml"
    assert inspected["info"]["dynamic_validated"] is False
    assert inspected["info"]["node_names"] == ["make_prompt"]

    rc, validated = _run_json(
        capsys, ["--json", "validate", str(plugin_dir / "plugin.yaml")]
    )
    assert rc == 0
    assert validated["info"]["dynamic_validated"] is True

    rc, enabled = _run_json(
        capsys,
        ["--json", "enable", "decl-cli", "--path", str(plugin_dir), "--home", str(home)],
    )
    assert rc == 0
    assert enabled["status"]["sha256"] == pinned
    assert enabled["status"]["state"] == "enabled"

    rc, status_payload = _run_json(
        capsys, ["--json", "status", "decl-cli", "--home", str(home)]
    )
    assert rc == 0
    assert status_payload["sha256"] == pinned
    assert status_payload["actual_sha256"] == pinned
    assert status_payload["drift"] is False
    assert status_payload["allowlist"] == {
        "path": str(plugin_dir.resolve()),
        "sha256": pinned,
    }
    assert status_payload["info"]["format"] == "declarative"
    assert status_payload["info"]["name"] == "decl-cli"

    rc, listed = _run_json(capsys, ["--json", "list", "--home", str(home)])
    assert rc == 0
    entries = {item["name"]: item for item in listed["plugins"]}
    assert "decl-cli" in entries
    assert entries["decl-cli"]["metadata"]["format"] == "declarative"
    assert entries["decl-cli"]["metadata"]["node_names"] == ["make_prompt"]

    rc, tested = _run_json(
        capsys,
        [
            "--json",
            "test",
            "decl-cli",
            "--home",
            str(home),
            "--state",
            '{"name": "Ann"}',
        ],
    )
    assert rc == 0
    assert tested["engines"]["minigraph"]["output"]["prompt"] == "hi Ann"

    # 修改被引用模板：未 refresh 的 reload 报 INTEGRITY。
    (plugin_dir / "prompt.md").write_text("yo {{name}}", encoding="utf-8", newline="\n")
    rc, drifted = _run_json(capsys, ["--json", "reload", "decl-cli", "--home", str(home)])
    assert rc == 1
    assert drifted["error"]["code"] == "INTEGRITY"

    rc, refreshed = _run_json(
        capsys,
        ["--json", "reload", "decl-cli", "--refresh", "--home", str(home)],
    )
    assert rc == 0
    assert refreshed["status"]["sha256"] == _decl_sha(plugin_dir)

    rc, tested_v2 = _run_json(
        capsys,
        [
            "--json",
            "test",
            "decl-cli",
            "--home",
            str(home),
            "--state",
            '{"name": "Ann"}',
        ],
    )
    assert rc == 0
    assert tested_v2["engines"]["minigraph"]["output"]["prompt"] == "yo Ann"

    rc, disabled = _run_json(capsys, ["--json", "disable", "decl-cli", "--home", str(home)])
    assert rc == 0
    assert disabled["status"]["state"] == "disabled"


def test_declarative_json_cli_validate_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin_dir = _write_decl(
        tmp_path / "decl-json-cli",
        name="decl-json-cli",
        format="json",
        nodes=[{"name": "tpl", "kind": "template", "template": "ok"}],
    )
    rc, validated = _run_json(
        capsys, ["--json", "validate", str(plugin_dir / "plugin.json")]
    )
    assert rc == 0
    assert validated["info"]["entry"] == "plugin.json"
    assert validated["info"]["format"] == "declarative"


# --- 安全：恶意表达式 / 未知字段 / kind / 路径 ---------------------------------


@pytest.mark.parametrize(
    "template_value",
    [
        "{{ __import__('os').system('echo pwn') }}",
        "{{ a + b }}",
        "{{ a.b() }}",
        "{{ a.__class__ }}",
        "{% if x %}yes{% endif %}",
        "{# comment #}",
        "{{ unclosed",
    ],
)
def test_declarative_malicious_template_expressions_rejected(
    tmp_path: Path, template_value: str
) -> None:
    plugin_dir = _write_decl(
        tmp_path / "evil",
        name="evil",
        nodes=[{"name": "x", "kind": "template", "template": template_value}],
    )
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginValidationError) as excinfo:
        manager.inspect_path(plugin_dir)
    assert excinfo.value.code == "VALIDATION"


def test_declarative_malicious_template_file_content_rejected(tmp_path: Path) -> None:
    plugin_dir = _write_decl(
        tmp_path / "evil-file",
        name="evil-file",
        nodes=[{"name": "x", "kind": "template", "template_file": "tpl.md"}],
        template_files={"tpl.md": "{{ __import__('os').system('id') }}"},
    )
    manager = PluginManager(tmp_path / "home")
    # 静态 inspect 与动态 validate 都拒绝；不执行任何代码。
    with pytest.raises(PluginValidationError):
        manager.inspect_path(plugin_dir)
    with pytest.raises(PluginValidationError):
        manager.validate_path(plugin_dir)


@pytest.mark.parametrize(
    "manifest_text",
    [
        # 未知顶层字段
        ("name: x\nversion: 0.1.0\napi_version: \"1\"\nunknown_field: 1\n"
        "extension_points: [node_factory]\nnodes:\n"
        "  - name: t\n    kind: template\n    template: hi\n"),
        # 未知 kind
        ("name: x\nversion: 0.1.0\napi_version: \"1\"\n"
        "extension_points: [node_factory]\nnodes:\n"
        "  - name: t\n    kind: eval\n    template: hi\n"),
        # 节点未知字段
        ("name: x\nversion: 0.1.0\napi_version: \"1\"\n"
        "extension_points: [node_factory]\nnodes:\n"
        "  - name: t\n    kind: template\n    template: hi\n    code: 1\n"),
        # template 与 template_file 同时提供
        ("name: x\nversion: 0.1.0\napi_version: \"1\"\n"
        "extension_points: [node_factory]\nnodes:\n"
        "  - name: t\n    kind: template\n    template: hi\n    template_file: tpl.md\n"),
        # 未声明的模板文件引用（文件不存在）
        ("name: x\nversion: 0.1.0\napi_version: \"1\"\n"
        "extension_points: [node_factory]\nnodes:\n"
        "  - name: t\n    kind: template\n    template_file: missing.md\n"),
        # 条件操作符不在白名单
        ("name: x\nversion: 0.1.0\napi_version: \"1\"\n"
        "extension_points: [node_factory]\nnodes:\n"
        "  - name: t\n    kind: if\n    output: r\n"
        "    condition:\n      op: __import__\n      path: a\n"),
        # map 使用非法状态路径
        ("name: x\nversion: 0.1.0\napi_version: \"1\"\n"
        "extension_points: [node_factory]\nnodes:\n"
        "  - name: t\n    kind: map\n    mapping:\n      out: '__import__(\"os\")'\n"),
        # 禁止在 manifest 写 sha256
        ("name: x\nversion: 0.1.0\napi_version: \"1\"\nsha256: deadbeef\n"
        "extension_points: [node_factory]\nnodes:\n"
        "  - name: t\n    kind: template\n    template: hi\n"),
        # 重复节点名
        ("name: x\nversion: 0.1.0\napi_version: \"1\"\n"
        "extension_points: [node_factory]\nnodes:\n"
        "  - name: t\n    kind: template\n    template: a\n"
        "  - name: t\n    kind: template\n    template: b\n"),
    ],
)
def test_declarative_invalid_manifest_rejected_as_validation(
    tmp_path: Path, manifest_text: str
) -> None:
    plugin_dir = _write_decl(tmp_path / "bad", raw_manifest=manifest_text)
    manager = PluginManager(tmp_path / "home")
    for call in (manager.inspect_path, manager.validate_path):
        with pytest.raises(PluginValidationError) as excinfo:
            call(plugin_dir)
        assert excinfo.value.code == "VALIDATION"
        assert excinfo.value.details.get("additional") is None or isinstance(
            excinfo.value.details.get("additional"), (list, tuple)
        )


def test_declarative_api_version_and_path_escape_codes(tmp_path: Path) -> None:
    bad_api = _write_decl(tmp_path / "bad-api", name="bad-api", api_version="2")
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginApiVersionError) as excinfo2:
        manager.inspect_path(bad_api)
    assert excinfo2.value.code == "API_VERSION"

    escape = _write_decl(
        tmp_path / "escape",
        name="escape",
        nodes=[{"name": "t", "kind": "template", "template_file": "../outside.md"}],
    )
    with pytest.raises(PluginPathError) as excinfo3:
        manager.inspect_path(escape)
    assert excinfo3.value.code == "PATH_ESCAPE"

    missing_dir = tmp_path / "no-entry"
    missing_dir.mkdir()

    with pytest.raises(PluginNotFoundError) as excinfo4:
        manager.inspect_path(missing_dir)
    assert excinfo4.value.code == "NOT_FOUND"


def test_declarative_template_file_symlink_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("hi", encoding="utf-8")
    plugin_dir = _write_decl(
        tmp_path / "symlink-plugin",
        name="symlink-plugin",
        nodes=[{"name": "t", "kind": "template", "template_file": "tpl.md"}],
    )
    _symlink_or_skip(outside, plugin_dir / "tpl.md")
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginPathError) as excinfo:
        manager.inspect_path(plugin_dir)
    assert excinfo.value.code == "PATH_ESCAPE"
    with pytest.raises(PluginPathError):
        manager.validate_path(plugin_dir)


def test_declarative_hash_precedes_validation_on_drift(tmp_path: Path) -> None:
    plugin_dir = _write_decl(
        tmp_path / "hash-first",
        name="hash-first",
        nodes=[{"name": "t", "kind": "template", "template": "v1"}],
    )
    home = tmp_path / "home"
    manager = PluginManager(home)
    manager.enable("hash-first", plugin_dir)
    # 同时引入漂移与非法 kind：hash 不匹配必须优先报 INTEGRITY。
    (plugin_dir / "plugin.yaml").write_text(
        "name: hash-first\nversion: 0.1.0\napi_version: \"2\"\n"
        "extension_points: [node_factory]\nnodes:\n"
        "  - name: t\n    kind: eval\n",
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(PluginIntegrityError) as excinfo:
        manager.reload("hash-first")
    assert excinfo.value.code == "INTEGRITY"
    assert excinfo.value.details["expected_sha256"] != excinfo.value.details["actual_sha256"]


# --- YAML 子集解析 ------------------------------------------------------------


def test_yaml_subset_block_scalar_quotes_comments_inline_lists(tmp_path: Path) -> None:
    manifest = (
        "# 注释\n"
        "name: 'yaml-demo'  # 行内注释\n"
        "version: \"0.1.0\"\n"
        "api_version: \"1\"\n"
        "extension_points: [node_factory]\n"
        "nodes:\n"
        "  - name: tpl\n"
        "    kind: template\n"
        "    template: |\n"
        "      Line1 {{user.name}}\n"
        "      Line2\n"
        "    output: text\n"
        "  - name: flag\n"
        "    kind: if\n"
        "    condition:\n"
        "      op: ==\n"
        "      path: user.name\n"
        "      value: Ann\n"
        "    output: matched\n"
    )
    plugin_dir = _write_decl(tmp_path / "yaml-demo", raw_manifest=manifest)
    manager = PluginManager(tmp_path / "home")
    info = manager.inspect_path(plugin_dir)
    assert info.name == "yaml-demo"
    assert info.node_names == ("flag", "tpl")
    manager.enable("yaml-demo", plugin_dir)
    compiled = _compile(manager, _single_dag("tpl"))
    assert compiled.invoke({"user": {"name": "Ann"}})["text"] == "Line1 Ann\nLine2\n"
    compiled = _compile(manager, _single_dag("flag"))
    assert compiled.invoke({"user": {"name": "Ann"}})["matched"] is True
    assert compiled.invoke({"user": {"name": "Bob"}})["matched"] is False


# --- 回归：多入口冲突 / 自定义 loader 共存 / 资源上限 / allowlist format ---


def _write_python_plugin(directory: Path, name: str = "py-demo") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.py").write_text(
        "from loop_graph_core.plugins import Plugin, plugin_node\n"
        "@plugin_node('py_node')\n"
        "def build(node):\n"
        "    return lambda state: {'text': 'py:' + str(state.get('x', ''))}\n"
        f"PLUGIN = Plugin(name={name!r}, version='0.1.0', api_version='1')\n",
        encoding="utf-8",
        newline="\n",
    )
    return directory


@pytest.mark.parametrize(
    "markers",
    [
        ("plugin.yaml", "plugin.json"),
        ("plugin.py", "plugin.yaml"),
        ("plugin.py", "plugin.json"),
    ],
)
def test_mixed_entry_markers_rejected_for_directory_and_direct_files(
    tmp_path: Path, markers: tuple[str, str]
) -> None:
    plugin_dir = tmp_path / ("mixed-" + "-".join(m.replace(".", "_") for m in markers))
    plugin_dir.mkdir()
    for index, marker in enumerate(markers):
        if marker == "plugin.py":
            content = (
                "from loop_graph_core.plugins import Plugin\n"
                f"PLUGIN = Plugin(name='mixed', version='0.1.{index}')\n"
            )
        elif marker == "plugin.json":
            content = json.dumps(
                {"name": "mixed", "version": "0.1.0", "api_version": "1", "nodes": []}
            )
        else:
            content = 'name: mixed\nversion: "0.1.0"\napi_version: "1"\nnodes: []\n'
        (plugin_dir / marker).write_text(content, encoding="utf-8", newline="\n")

    home = tmp_path / "home"
    manager = PluginManager(home)
    candidates: list[Path] = [plugin_dir, *(plugin_dir / marker for marker in markers)]
    for candidate in candidates:
        with pytest.raises(PluginValidationError) as excinfo:
            detect_plugin_format(candidate)
        assert excinfo.value.code == "VALIDATION"
        with pytest.raises(PluginValidationError) as inspect_exc:
            manager.inspect_path(candidate)
        assert inspect_exc.value.code == "VALIDATION"
        with pytest.raises(PluginValidationError) as enable_exc:
            manager.enable("mixed", candidate)
        assert enable_exc.value.code == "VALIDATION"
    assert not _allowlist_file(home).exists()


@pytest.mark.parametrize("kind", ["python", "declarative"])
def test_single_entry_direct_file_enable_survives_sync_and_reload(
    tmp_path: Path, kind: str
) -> None:
    if kind == "python":
        plugin_dir = _write_python_plugin(tmp_path / "single-py", name="single-py")
        entry = plugin_dir / "plugin.py"
        expected_format = PLUGIN_FORMAT_PYTHON
        name = "single-py"
    else:
        plugin_dir = _write_decl(
            tmp_path / "single-decl",
            name="single-decl",
            nodes=[{"name": "tpl", "kind": "template", "template": "ok"}],
        )
        entry = plugin_dir / "plugin.yaml"
        expected_format = PLUGIN_FORMAT_DECLARATIVE
        name = "single-decl"

    home = tmp_path / "home"
    manager = PluginManager(home)
    status = manager.enable(name, entry)
    assert status.state == "enabled"
    allow = json.loads(_allowlist_file(home).read_text(encoding="utf-8"))
    assert allow["enabled"][name]["path"] == str(plugin_dir.resolve())
    assert allow["enabled"][name]["format"] == expected_format

    host = PluginManager(home)
    sync_result = host.sync_from_disk()
    assert sync_result.applied == (name,)
    assert sync_result.failures == ()
    assert host.reload(name).state == "enabled"


class _CustomMarkerLoader:
    """测试用自定义 loader：以目录内 `custom.marker` 作为格式入口（无内置标记）。"""

    def __init__(self, format_id: str = "custom", marker: str = "custom.marker") -> None:
        self.format_id = format_id
        self.marker = marker
        self.calls: dict[str, int] = {
            "can_load": 0,
            "read_pinned": 0,
            "inspect": 0,
            "load": 0,
        }

    def _root(self, path: str | Path) -> Path:
        candidate = Path(path)
        return candidate if candidate.is_dir() else candidate.parent

    def can_load(self, path: str | Path) -> bool:
        self.calls["can_load"] += 1
        candidate = Path(path)
        if candidate.is_dir():
            return (candidate / self.marker).is_file()
        return candidate.is_file() and candidate.name == self.marker

    def read_pinned(self, path: str | Path) -> PinnedPlugin:
        self.calls["read_pinned"] += 1
        root = self._root(path).resolve()
        data = (root / self.marker).read_bytes()
        files = {self.marker: data}
        return PinnedPlugin(
            root=root,
            entry_bytes=data,
            manifest_bytes=None,
            sha256=_adr_sha256(files),
            manifest=None,
            format=self.format_id,
            files=MappingProxyType(files),
            entry_file=self.marker,
        )

    def read_pinned_parsed(self, path: str | Path) -> PinnedPlugin:
        return self.read_pinned(path)

    def inspect(
        self, target: PinnedPlugin | str | Path, pinned: PinnedPlugin | None = None
    ) -> PluginInfo:
        self.calls["inspect"] += 1
        raw = (
            target
            if isinstance(target, PinnedPlugin)
            else (pinned if pinned is not None else self.read_pinned(target))
        )
        if raw.format != self.format_id:
            raise PluginValidationError(
                f"自定义 loader 无法解析格式为 {raw.format!r} 的 pinned 字节"
            )
        return PluginInfo(
            name="custom-demo",
            version="0.1.0",
            api_version="1",
            entry=self.marker,
            extension_points=("node_factory",),
            node_names=("custom_node",),
            permissions=(),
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
        self.calls["load"] += 1
        if pinned.format != self.format_id:
            raise PluginValidationError(
                f"自定义 loader 无法加载格式为 {pinned.format!r} 的 pinned 字节"
            )
        if expected_sha is not None and pinned.sha256 != expected_sha:
            raise PluginIntegrityError("自定义插件哈希与 allowlist 不一致")
        if expected_name is not None and expected_name != "custom-demo":
            raise PluginValidationError(
                f"插件期望名字不一致：{expected_name!r} != 'custom-demo'"
            )
        content = pinned.entry_bytes.decode("utf-8")

        def factory(dag_node: Any) -> Any:
            del dag_node

            def run(state: Mapping[str, Any]) -> Mapping[str, Any]:
                return {"text": f"custom:{content}:{state.get('x', '')}"}

            return run

        module = types.ModuleType(f"custom_loader_{id(self)}")
        generation = PluginGeneration(
            version="0.1.0",
            sha256=pinned.sha256,
            module=module,
            factories=MappingProxyType({"custom_node": factory}),
            loaded_at="2026-01-01T00:00:00Z",
        )
        info = PluginInfo(
            name="custom-demo",
            version="0.1.0",
            api_version="1",
            entry=self.marker,
            extension_points=("node_factory",),
            node_names=("custom_node",),
            permissions=(),
            dynamic_validated=True,
            format=self.format_id,
        )
        return LoadedPlugin(
            info=info,
            generation=generation,
            root=pinned.root,
            sha256=pinned.sha256,
            version="0.1.0",
            node_names=("custom_node",),
            format=self.format_id,
        )


def test_custom_loader_coexists_with_default_loaders_full_lifecycle(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "custom-plugin"
    plugin_dir.mkdir()
    (plugin_dir / "custom.marker").write_text("hello", encoding="utf-8")
    home = tmp_path / "home"
    loader = _CustomMarkerLoader()
    manager = PluginManager(home, loaders=[*default_loaders(), loader])

    info = manager.inspect_path(plugin_dir)
    assert info.format == "custom"
    assert info.node_names == ("custom_node",)
    assert loader.calls["inspect"] >= 1
    assert loader.calls["read_pinned"] >= 1

    status = manager.enable("custom-demo", plugin_dir)
    assert status.state == "enabled"
    allow = json.loads(_allowlist_file(home).read_text(encoding="utf-8"))
    assert allow["enabled"]["custom-demo"]["path"] == str(plugin_dir.resolve())
    assert allow["enabled"]["custom-demo"]["format"] == "custom"
    compiled = _compile(manager, _single_dag("custom_node"))
    assert compiled.invoke({"x": "hi"})["text"] == "custom:hello:hi"

    host_loader = _CustomMarkerLoader()
    host = PluginManager(home, loaders=[*default_loaders(), host_loader])
    sync_result = host.sync_from_disk()
    assert sync_result.applied == ("custom-demo",)
    assert sync_result.failures == ()
    assert host_loader.calls["read_pinned"] >= 1
    assert host_loader.calls["load"] >= 1
    # 显式 format 分派直接命中自定义 loader，不再回退路径 can_load 探测。
    assert host_loader.calls["can_load"] == 0
    compiled_host = _compile(host, _single_dag("custom_node"))
    assert compiled_host.invoke({"x": "yo"})["text"] == "custom:hello:yo"

    assert host.inspect_path(plugin_dir).format == "custom"
    reloaded = host.reload("custom-demo")
    assert reloaded.state == "enabled"
    assert host_loader.calls["load"] >= 2


def test_ambiguous_custom_loaders_fail_closed(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "custom-ambiguous"
    plugin_dir.mkdir()
    (plugin_dir / "custom.marker").write_text("hello", encoding="utf-8")
    first = _CustomMarkerLoader("custom", "custom.marker")
    second = _CustomMarkerLoader("custom2", "custom.marker")
    manager = PluginManager(
        tmp_path / "home", loaders=[*default_loaders(), first, second]
    )
    with pytest.raises(PluginValidationError) as excinfo:
        manager.inspect_path(plugin_dir)
    assert excinfo.value.code == "VALIDATION"
    with pytest.raises(PluginValidationError) as enable_exc:
        manager.enable("custom-demo", plugin_dir)
    assert enable_exc.value.code == "VALIDATION"


def test_declarative_template_symlink_swap_after_preflight_never_pins_outside_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside-secret.md"
    outside.write_text("TOP-SECRET-OUTSIDE-CONTENT", encoding="utf-8")
    plugin_dir = _write_decl(
        tmp_path / "swap-plugin",
        name="swap-plugin",
        nodes=[{"name": "t", "kind": "template", "template_file": "tpl.md"}],
        template_files={"tpl.md": "safe v1"},
    )
    probe = tmp_path / "probe-link"
    _symlink_or_skip(outside, probe)
    probe.unlink()

    target = plugin_dir / "tpl.md"
    target_key = os.path.normcase(os.path.abspath(str(target)))
    real_open = os.open
    fired = {"done": False}

    def racing_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        try:
            key = os.path.normcase(os.path.abspath(str(path)))
        except (TypeError, ValueError):
            key = ""
        if not fired["done"] and key == target_key:
            fired["done"] = True
            os.unlink(target)
            os.symlink(outside, target)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(declarative_module.os, "open", racing_open)
    home = tmp_path / "home"
    manager = PluginManager(home)
    with pytest.raises((PluginPathError, PluginIntegrityError)) as excinfo:
        manager.enable("swap-plugin", plugin_dir)
    assert excinfo.value.code in ("PATH_ESCAPE", "INTEGRITY")
    assert fired["done"] is True
    assert not _allowlist_file(home).exists()


def test_declarative_resource_limits_oversized_manifest_and_template(
    tmp_path: Path,
) -> None:
    big_manifest_dir = tmp_path / "big-manifest"
    big_manifest_dir.mkdir()
    prefix = b"name: big\nversion: 0.1.0\napi_version: \"1\"\nnodes: []\n"
    padding = b"#" * (DECLARATIVE_MAX_MANIFEST_BYTES + 1 - len(prefix))
    (big_manifest_dir / "plugin.yaml").write_bytes(prefix + padding)
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginValidationError) as manifest_exc:
        manager.inspect_path(big_manifest_dir)
    assert manifest_exc.value.code == "VALIDATION"

    big_template_dir = _write_decl(
        tmp_path / "big-template",
        name="big-template",
        nodes=[{"name": "t", "kind": "template", "template_file": "tpl.md"}],
        template_files={"tpl.md": "a" * (DECLARATIVE_MAX_TEMPLATE_BYTES + 1)},
    )
    with pytest.raises(PluginValidationError) as template_exc:
        manager.inspect_path(big_template_dir)
    assert template_exc.value.code == "VALIDATION"

    # 边界：恰好等于上限的 manifest / 模板应可通过。
    boundary_dir = tmp_path / "boundary-manifest"
    boundary_dir.mkdir()
    base = prefix
    remaining = DECLARATIVE_MAX_MANIFEST_BYTES - len(base)
    boundary_manifest = base + b"#" + b"x" * (remaining - 1)
    assert len(boundary_manifest) == DECLARATIVE_MAX_MANIFEST_BYTES
    (boundary_dir / "plugin.yaml").write_bytes(boundary_manifest)
    assert manager.inspect_path(boundary_dir).name == "big"

    boundary_template_dir = _write_decl(
        tmp_path / "boundary-template",
        name="boundary-template",
        nodes=[{"name": "t", "kind": "template", "template_file": "tpl.md"}],
        template_files={"tpl.md": "b" * DECLARATIVE_MAX_TEMPLATE_BYTES},
    )
    assert manager.inspect_path(boundary_template_dir).name == "boundary-template"


def test_declarative_resource_limits_refs_nodes_and_package_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = PluginManager(tmp_path / "home")

    too_many_refs = _write_decl(
        tmp_path / "many-refs",
        name="many-refs",
        nodes=[
            {"name": f"t{index}", "kind": "template", "template_file": f"t{index}.md"}
            for index in range(DECLARATIVE_MAX_REFERENCED_FILES + 1)
        ],
    )
    with pytest.raises(PluginValidationError) as refs_exc:
        manager.inspect_path(too_many_refs)
    assert refs_exc.value.code == "VALIDATION"

    too_many_nodes = _write_decl(
        tmp_path / "many-nodes",
        name="many-nodes",
        nodes=[
            {"name": f"n{index}", "kind": "template", "template": "x"}
            for index in range(DECLARATIVE_MAX_NODES + 1)
        ],
    )
    with pytest.raises(PluginValidationError) as nodes_exc:
        manager.inspect_path(too_many_nodes)
    assert nodes_exc.value.code == "VALIDATION"

    boundary_nodes = _write_decl(
        tmp_path / "boundary-nodes",
        name="boundary-nodes",
        nodes=[
            {"name": f"b{index}", "kind": "template", "template": "x"}
            for index in range(DECLARATIVE_MAX_NODES)
        ],
    )
    assert len(manager.inspect_path(boundary_nodes).node_names) == DECLARATIVE_MAX_NODES

    package_dir = _write_decl(
        tmp_path / "package-total",
        name="package-total",
        nodes=[
            {"name": "t1", "kind": "template", "template_file": "a.md"},
            {"name": "t2", "kind": "template", "template_file": "b.md"},
        ],
        template_files={"a.md": "a" * 3000, "b.md": "b" * 3000},
    )
    monkeypatch.setattr(declarative_module, "DECLARATIVE_MAX_PACKAGE_BYTES", 4096)
    with pytest.raises(PluginValidationError) as package_exc:
        manager.inspect_path(package_dir)
    assert package_exc.value.code == "VALIDATION"


def test_declarative_resource_limits_deep_yaml_json_and_conditions(tmp_path: Path) -> None:
    manager = PluginManager(tmp_path / "home")

    yaml_lines: list[str] = []
    for index in range(DECLARATIVE_MAX_NESTING_DEPTH + 2):
        yaml_lines.append("  " * index + f"k{index}:")
    yaml_lines.append("  " * (DECLARATIVE_MAX_NESTING_DEPTH + 2) + "leaf: 1")
    deep_yaml_dir = _write_decl(
        tmp_path / "deep-yaml",
        raw_manifest="\n".join(yaml_lines) + "\n",
    )
    with pytest.raises(PluginValidationError) as yaml_exc:
        manager.inspect_path(deep_yaml_dir)
    assert yaml_exc.value.code == "VALIDATION"

    depth = DECLARATIVE_MAX_NESTING_DEPTH + 3
    deep_json = (
        '{"name":"deep-json","version":"0.1.0","api_version":"1","nodes":[],"extra":'
        + '{"a":' * depth
        + "1"
        + "}" * depth
        + "}"
    )
    deep_json_dir = _write_decl(
        tmp_path / "deep-json", format="json", raw_manifest=deep_json
    )
    with pytest.raises(PluginValidationError) as json_exc:
        manager.inspect_path(deep_json_dir)
    assert json_exc.value.code == "VALIDATION"

    # 极端深层 JSON 触发 Python 递归上限时必须稳定映射为 VALIDATION。
    extreme_depth = 1500
    extreme_json = (
        '{"name":"extreme","version":"0.1.0","api_version":"1","extra":'
        + '{"a":' * extreme_depth
        + "1"
        + "}" * extreme_depth
        + "}"
    )
    extreme_dir = _write_decl(
        tmp_path / "extreme-json", format="json", raw_manifest=extreme_json
    )
    with pytest.raises(PluginValidationError) as extreme_exc:
        manager.inspect_path(extreme_dir)
    assert extreme_exc.value.code == "VALIDATION"

    nested_condition: Any = {"op": "exists", "path": "a.b"}
    for index in range(DECLARATIVE_MAX_NESTING_DEPTH + 2):
        nested_condition = {"op": "not", "arg": nested_condition}
    condition_dir = _write_decl(
        tmp_path / "deep-condition",
        name="deep-condition",
        nodes=[
            {
                "name": "c",
                "kind": "if",
                "condition": nested_condition,
                "output": "r",
            }
        ],
    )
    with pytest.raises(PluginValidationError) as cond_exc:
        manager.inspect_path(condition_dir)
    assert cond_exc.value.code == "VALIDATION"


def test_declarative_json_duplicate_keys_rejected(tmp_path: Path) -> None:
    manager = PluginManager(tmp_path / "home")
    top_dup = (
        '{"name":"dup","version":"0.1.0","api_version":"1","nodes":[],"name":"dup2"}'
    )
    top_dir = _write_decl(tmp_path / "dup-top", format="json", raw_manifest=top_dup)
    with pytest.raises(PluginValidationError) as top_exc:
        manager.inspect_path(top_dir)
    assert top_exc.value.code == "VALIDATION"

    nested_dup = (
        '{"name":"dup","version":"0.1.0","api_version":"1","nodes":['
        '{"name":"t","kind":"template","template":"a","template":"b"}]}'
    )
    nested_dir = _write_decl(
        tmp_path / "dup-nested", format="json", raw_manifest=nested_dup
    )
    with pytest.raises(PluginValidationError) as nested_exc:
        manager.inspect_path(nested_dir)
    assert nested_exc.value.code == "VALIDATION"


def test_allowlist_format_legacy_missing_and_matching_sync_reload(tmp_path: Path) -> None:
    plugin_dir = _write_decl(
        tmp_path / "format-ok",
        name="format-ok",
        nodes=[{"name": "tpl", "kind": "template", "template": "v1"}],
    )
    sha = _decl_sha(plugin_dir)

    legacy_home = tmp_path / "legacy-home"
    _write_allowlist(
        legacy_home,
        {"format-ok": {"path": str(plugin_dir.resolve()), "sha256": sha}},
    )
    legacy_host = PluginManager(legacy_home)
    legacy_sync = legacy_host.sync_from_disk()
    assert legacy_sync.applied == ("format-ok",)
    assert legacy_sync.failures == ()
    assert legacy_host.reload("format-ok").state == "enabled"

    explicit_home = tmp_path / "explicit-home"
    _write_allowlist(
        explicit_home,
        {
            "format-ok": {
                "path": str(plugin_dir.resolve()),
                "sha256": sha,
                "format": "declarative",
            }
        },
    )
    explicit_host = PluginManager(explicit_home)
    explicit_sync = explicit_host.sync_from_disk()
    assert explicit_sync.applied == ("format-ok",)
    assert explicit_sync.failures == ()
    assert explicit_host.reload("format-ok").state == "enabled"


@pytest.mark.parametrize(
    "entry_format,path_kind",
    [
        ("ghost", "declarative"),
        ("python", "declarative"),
        ("declarative", "python"),
    ],
)
def test_allowlist_unknown_or_mismatched_format_fails_sync_and_reload(
    tmp_path: Path, entry_format: str, path_kind: str
) -> None:
    if path_kind == "declarative":
        plugin_dir = _write_decl(
            tmp_path / f"mismatch-{entry_format}",
            name="fmt-plugin",
            nodes=[{"name": "tpl", "kind": "template", "template": "v1"}],
        )
        sha = _decl_sha(plugin_dir)
    else:
        plugin_dir = _write_python_plugin(tmp_path / "mismatch-python", name="fmt-plugin")
        sha = _adr_sha256({"plugin.py": (plugin_dir / "plugin.py").read_bytes()})
    home = tmp_path / "home"
    _write_allowlist(
        home,
        {
            "fmt-plugin": {
                "path": str(plugin_dir.resolve()),
                "sha256": sha,
                "format": entry_format,
            }
        },
    )
    host = PluginManager(home)
    result = host.sync_from_disk()
    assert result.applied == ()
    assert len(result.failures) == 1
    assert result.failures[0].plugin == "fmt-plugin"
    assert result.failures[0].code == "VALIDATION"
    status = host.status("fmt-plugin")
    assert status.state == "rolled_back"
    assert status.last_error_code == "VALIDATION"

    with pytest.raises(PluginValidationError) as reload_exc:
        host.reload("fmt-plugin")
    assert reload_exc.value.code == "VALIDATION"
    assert host.status("fmt-plugin").state == "rolled_back"


def test_allowlist_mismatch_enable_and_reload_failure_recorded(tmp_path: Path) -> None:
    plugin_dir = _write_decl(
        tmp_path / "format-reload",
        name="format-reload",
        nodes=[{"name": "tpl", "kind": "template", "template": "v1"}],
    )
    home = tmp_path / "home"
    manager = PluginManager(home)
    manager.enable("format-reload", plugin_dir)
    allow_path = _allowlist_file(home)
    data = json.loads(allow_path.read_text(encoding="utf-8"))
    data["enabled"]["format-reload"]["format"] = "python"
    allow_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(PluginValidationError) as reload_exc:
        manager.reload("format-reload")
    assert reload_exc.value.code == "VALIDATION"
    status = manager.status("format-reload")
    assert status.state == "rolled_back"
    assert status.last_error_code == "VALIDATION"

    data["enabled"]["format-reload"]["format"] = "ghost"
    allow_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(PluginValidationError) as reload_exc2:
        manager.reload("format-reload")
    assert reload_exc2.value.code == "VALIDATION"
    assert manager.status("format-reload").last_error_code == "VALIDATION"

    with pytest.raises(PluginValidationError) as enable_exc:
        manager.enable("format-reload", plugin_dir, refresh=True)
    assert enable_exc.value.code == "VALIDATION"


# --- 第二轮复审回归：F-01 / F-03 / F-05 / N-01 / O-02 -----------------------


def test_custom_loader_direct_file_in_mixed_directory_rejected_everywhere(
    tmp_path: Path,
) -> None:
    plugin_dir = tmp_path / "custom-mixed"
    plugin_dir.mkdir()
    (plugin_dir / "plugin.py").write_text(
        "from loop_graph_core.plugins import Plugin\n"
        "PLUGIN = Plugin(name='custom-mixed', version='0.1.0')\n",
        encoding="utf-8",
        newline="\n",
    )
    (plugin_dir / "plugin.yaml").write_text(
        'name: custom-mixed\nversion: "0.1.0"\napi_version: "1"\nnodes: []\n',
        encoding="utf-8",
        newline="\n",
    )
    marker_bytes = b"hello"
    (plugin_dir / "custom.marker").write_bytes(marker_bytes)
    home = tmp_path / "home"
    loader = _CustomMarkerLoader()
    manager = PluginManager(home, loaders=[*default_loaders(), loader])
    custom_file = plugin_dir / "custom.marker"
    for candidate in (plugin_dir, custom_file):
        with pytest.raises(PluginValidationError) as inspect_exc:
            manager.inspect_path(candidate)
        assert inspect_exc.value.code == "VALIDATION"
        with pytest.raises(PluginValidationError) as enable_exc:
            manager.enable("custom-mixed", candidate)
        assert enable_exc.value.code == "VALIDATION"
    assert not _allowlist_file(home).exists()

    forged_home = tmp_path / "forged-home"
    _write_allowlist(
        forged_home,
        {
            "custom-mixed": {
                "path": str(plugin_dir.resolve()),
                "sha256": _adr_sha256({"custom.marker": marker_bytes}),
                "format": "custom",
            }
        },
    )
    forged_host = PluginManager(
        forged_home, loaders=[*default_loaders(), _CustomMarkerLoader()]
    )
    result = forged_host.sync_from_disk()
    assert result.applied == ()
    assert len(result.failures) == 1
    assert result.failures[0].code == "VALIDATION"
    assert forged_host.status("custom-mixed").state == "rolled_back"


def test_custom_loader_direct_file_in_custom_only_directory_works(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "custom-only"
    plugin_dir.mkdir()
    (plugin_dir / "custom.marker").write_text("only-custom", encoding="utf-8")
    home = tmp_path / "home"
    loader = _CustomMarkerLoader()
    manager = PluginManager(home, loaders=[*default_loaders(), loader])
    custom_file = plugin_dir / "custom.marker"
    info = manager.inspect_path(custom_file)
    assert info.format == "custom"
    status = manager.enable("custom-demo", custom_file)
    assert status.state == "enabled"
    allow = json.loads(_allowlist_file(home).read_text(encoding="utf-8"))
    assert allow["enabled"]["custom-demo"]["path"] == str(plugin_dir.resolve())
    assert allow["enabled"]["custom-demo"]["format"] == "custom"

    host_loader = _CustomMarkerLoader()
    host = PluginManager(home, loaders=[*default_loaders(), host_loader])
    sync_result = host.sync_from_disk()
    assert sync_result.applied == ("custom-demo",)
    assert sync_result.failures == ()
    assert host.reload("custom-demo").state == "enabled"


def test_stat_identity_fails_closed_when_inode_missing() -> None:
    fake_zero = types.SimpleNamespace(
        st_dev=1,
        st_ino=0,
        st_size=10,
        st_mtime_ns=123,
        st_mode=0o100644,
    )
    with pytest.raises(PluginIntegrityError) as excinfo:
        declarative_module._stat_identity(fake_zero)
    assert excinfo.value.code == "INTEGRITY"

    fake_ok = types.SimpleNamespace(st_dev=1, st_ino=42)
    assert declarative_module._stat_identity(fake_ok) == (1, 42)


def test_declarative_manifest_symlink_swap_after_preflight_never_pins_outside_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin_dir = _write_decl(
        tmp_path / "swap-manifest",
        name="swap-manifest",
        nodes=[{"name": "t", "kind": "template", "template": "safe v1"}],
    )
    manifest = plugin_dir / "plugin.yaml"
    original = manifest.read_bytes()
    replacement = original.replace(b"swap-manifest", b"evil-manifest")
    assert len(replacement) == len(original)
    assert replacement != original
    outside = tmp_path / "outside-manifest.yaml"
    outside.write_bytes(replacement)
    manifest_stat = os.stat(manifest)
    os.utime(outside, ns=(manifest_stat.st_atime_ns, manifest_stat.st_mtime_ns))

    probe = tmp_path / "probe-manifest-link"
    _symlink_or_skip(outside, probe)
    probe.unlink()

    manifest_key = os.path.normcase(os.path.abspath(str(manifest)))
    real_open = os.open
    fired = {"done": False}

    def racing_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        try:
            key = os.path.normcase(os.path.abspath(str(path)))
        except (TypeError, ValueError):
            key = ""
        if not fired["done"] and key == manifest_key:
            fired["done"] = True
            os.unlink(manifest)
            os.symlink(outside, manifest)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(declarative_module.os, "open", racing_open)
    home = tmp_path / "home"
    manager = PluginManager(home)
    with pytest.raises((PluginPathError, PluginIntegrityError)) as excinfo:
        manager.enable("swap-manifest", plugin_dir)
    assert excinfo.value.code in ("PATH_ESCAPE", "INTEGRITY")
    assert fired["done"] is True
    assert not _allowlist_file(home).exists()


def test_rolled_back_allow_entry_retries_after_format_fix(tmp_path: Path) -> None:
    plugin_dir = _write_decl(
        tmp_path / "retry-format",
        name="retry-format",
        nodes=[{"name": "tpl", "kind": "template", "template": "v1"}],
    )
    sha = _decl_sha(plugin_dir)
    home = tmp_path / "home"
    _write_allowlist(
        home,
        {
            "retry-format": {
                "path": str(plugin_dir.resolve()),
                "sha256": sha,
                "format": "python",
            }
        },
    )
    host = PluginManager(home)
    first = host.sync_from_disk()
    assert first.applied == ()
    assert len(first.failures) == 1
    assert first.failures[0].code == "VALIDATION"
    status = host.status("retry-format")
    assert status.state == "rolled_back"
    assert status.last_error_code == "VALIDATION"

    allow_path = _allowlist_file(home)
    data = json.loads(allow_path.read_text(encoding="utf-8"))
    data["enabled"]["retry-format"]["format"] = "declarative"
    allow_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    second = host.sync_from_disk()
    assert second.applied == ("retry-format",)
    assert second.failures == ()
    assert host.reload("retry-format").state == "enabled"


def test_unmarked_directory_public_format_loader_and_manifest_compat(
    tmp_path: Path,
) -> None:
    empty_dir = tmp_path / "empty-dir"
    empty_dir.mkdir()
    assert detect_plugin_format(empty_dir) == PLUGIN_FORMAT_PYTHON
    assert PythonPluginLoader().can_load(empty_dir) is True
    assert DeclarativePluginLoader().can_load(empty_dir) is False
    assert isinstance(detect_loader(empty_dir), PythonPluginLoader)

    home = tmp_path / "home"
    manager = PluginManager(home)
    with pytest.raises(PluginNotFoundError) as inspect_exc:
        manager.inspect_path(empty_dir)
    assert inspect_exc.value.code == "NOT_FOUND"
    with pytest.raises(PluginNotFoundError) as enable_exc:
        manager.enable("empty", empty_dir)
    assert enable_exc.value.code == "NOT_FOUND"


def test_unmarked_directory_with_custom_only_registry_returns_not_found(
    tmp_path: Path,
) -> None:
    empty_dir = tmp_path / "unmarked-for-custom-only"
    empty_dir.mkdir()
    custom = _CustomMarkerLoader()
    with pytest.raises(PluginNotFoundError) as loader_exc:
        detect_loader(empty_dir, loaders=[custom])
    assert loader_exc.value.code == "NOT_FOUND"

    manager = PluginManager(tmp_path / "home", loaders=[custom])
    with pytest.raises(PluginNotFoundError) as inspect_exc:
        manager.inspect_path(empty_dir)
    assert inspect_exc.value.code == "NOT_FOUND"
    with pytest.raises(PluginNotFoundError) as enable_exc:
        manager.enable("empty-custom", empty_dir)
    assert enable_exc.value.code == "NOT_FOUND"


def test_yaml_line_limit_rejects_excess_and_accepts_boundary(tmp_path: Path) -> None:
    base = (
        "name: yaml-lines\n"
        "version: 0.1.0\n"
        'api_version: "1"\n'
        "extension_points: [node_factory]\n"
        "nodes:\n"
        "  - name: t\n"
        "    kind: template\n"
        "    template: hi\n"
    )
    base_lines = base.rstrip("\n").split("\n")
    excess_lines = base_lines + ["# pad"] * (
        DECLARATIVE_MAX_YAML_LINES + 1 - len(base_lines)
    )
    excess = "\n".join(excess_lines) + "\n"
    assert len(excess.split("\n")) - 1 == DECLARATIVE_MAX_YAML_LINES + 1
    excess_dir = _write_decl(tmp_path / "yaml-line-excess", raw_manifest=excess)
    manager = PluginManager(tmp_path / "home")
    with pytest.raises(PluginValidationError) as excinfo:
        manager.inspect_path(excess_dir)
    assert excinfo.value.code == "VALIDATION"

    boundary_lines = base_lines + ["# pad"] * (
        DECLARATIVE_MAX_YAML_LINES - len(base_lines)
    )
    boundary = "\n".join(boundary_lines)
    assert len(boundary.split("\n")) == DECLARATIVE_MAX_YAML_LINES
    boundary_dir = _write_decl(tmp_path / "yaml-line-boundary", raw_manifest=boundary)
    assert manager.inspect_path(boundary_dir).name == "yaml-lines"

    # 恰好 4096 条物理行且以换行结尾（常见文本文件形态）不得被误判超限。
    trailing_boundary = "\n".join(boundary_lines) + "\n"
    assert trailing_boundary.count("\n") == DECLARATIVE_MAX_YAML_LINES
    trailing_dir = _write_decl(
        tmp_path / "yaml-line-boundary-trailing", raw_manifest=trailing_boundary
    )
    assert manager.inspect_path(trailing_dir).name == "yaml-lines"
