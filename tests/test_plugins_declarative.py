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
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from loop_graph_core.graph import DagSpec, build_graph, compile_graph
from loop_graph_core.plugins import (
    PLUGIN_FORMAT_DECLARATIVE,
    PLUGIN_FORMAT_PYTHON,
    DeclarativePluginLoader,
    PluginApiVersionError,
    PluginDisabledError,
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
from loop_graph_core.plugins.manifest import inspect_pinned, read_pinned_raw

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
