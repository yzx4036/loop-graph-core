"""插件系统 CLI 契约测试（ADR 21 §7 / §10.3）。

覆盖：

- `--json` 单对象 / stderr 空 / 退出码 1 的表驱动错误码（USAGE / PATH_ESCAPE /
  INTEGRITY / API_VERSION / VALIDATION / NOT_FOUND / DISABLED）与根因优先；
- `init` → `inspect`（不执行探针）→ `validate`（执行探针）→ `enable` → `status`
  → `list` → `test` 全链；
- `watch` 磁盘观察不执行插件代码、NDJSON 事件字段、`disk_error` 映射与退出码；
- 文本模式成功 / 错误的 stdout / stderr 契约；
- CLI 只写磁盘 allowlist：独立宿主 `sync_from_disk()` 后才生效。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from loop_graph_core.graph import HAS_LANGGRAPH, DagSpec, build_graph, compile_graph
from loop_graph_core.plugins import PluginManager, cli

HOME_SUBDIR = ".loop-graph-core"
ALLOWLIST_NAME = "plugins.json"
ERROR_OBJECT_KEYS = {"ok", "command", "plugin", "error"}
ERROR_BODY_KEYS = {"code", "message", "details"}


# --- 测试工具 ----------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clean_plugin_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离宿主环境变量，避免发现路径影响断言。"""
    monkeypatch.delenv("LOOP_PLUGIN_PATHS", raising=False)


def _run(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, str, str]:
    rc = cli.main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _run_json(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, dict[str, Any]]:
    """运行 CLI 并断言 `--json` 契约：stdout 恰好一个 JSON 对象，stderr 为空。"""
    rc, out, err = _run(capsys, argv)
    assert err == "", f"stderr 必须为空：{err!r}"
    payload = json.loads(out)
    assert isinstance(payload, dict)
    return rc, payload


def _write_plugin(
    directory: Path,
    *,
    name: str,
    version: str = "0.1.0",
    node_type: str = "echo",
    api_literal: str | None = '"1"',
    tag: str = "v1",
    extra_top: str = "",
    manifest: str | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    api_part = "" if api_literal is None else f", api_version={api_literal}"
    source = (
        "from loop_graph_core.plugins import Plugin, plugin_node\n"
        f"{extra_top}\n"
        f"@plugin_node({node_type!r})\n"
        f"def build_{node_type}(node):\n"
        "    def run(state):\n"
        f"        return {{{node_type!r}: state.get('text', '') + ':{tag}'}}\n"
        "    return run\n\n"
        f"PLUGIN = Plugin(name={name!r}, version={version!r}{api_part})\n"
    )
    (directory / "plugin.py").write_text(source, encoding="utf-8")
    if manifest is not None:
        (directory / "plugin.toml").write_text(manifest, encoding="utf-8")
    return directory


def _allowlist_file(home: Path) -> Path:
    return home / HOME_SUBDIR / ALLOWLIST_NAME


def _dir_sha256(directory: Path) -> str:
    """按 ADR 21 §5.3 独立重算内容哈希。"""
    files: dict[str, bytes] = {"plugin.py": (directory / "plugin.py").read_bytes()}
    manifest = directory / "plugin.toml"
    if manifest.is_file():
        files["plugin.toml"] = manifest.read_bytes()
    digest = hashlib.sha256()
    for rel in sorted(files, key=lambda item: item.encode("utf-8")):
        rel_bytes = rel.encode("utf-8")
        content = files[rel]
        digest.update(len(rel_bytes).to_bytes(4, "big"))
        digest.update(rel_bytes)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _probe_line(marker: Path) -> str:
    return (
        "from pathlib import Path as _ProbePath\n"
        f"_ProbePath({str(marker)!r}).write_text('ran', encoding='utf-8')\n"
    )


def _assert_error_object(
    payload: dict[str, Any], *, code: str, command: str, plugin: str
) -> None:
    assert set(payload) == ERROR_OBJECT_KEYS
    assert payload["ok"] is False
    assert payload["command"] == command
    assert payload["plugin"] == plugin
    error = payload["error"]
    assert set(error) == ERROR_BODY_KEYS
    assert error["code"] == code
    assert isinstance(error["message"], str) and error["message"]
    assert isinstance(error["details"], dict)


# --- 用法错误（USAGE） -------------------------------------------------------


def test_usage_errors_json_table(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """argparse 用法错误与数值越界：`--json` 单对象 USAGE，stderr 空，退出 1。"""
    home = tmp_path / "home"
    cases: list[tuple[list[str], str, str]] = [
        (["--json"], "", ""),  # 缺子命令
        (["--json", "no-such-cmd"], "no-such-cmd", ""),  # 未知子命令
        (["--json", "enable", "echo-plugin"], "enable", "echo-plugin"),  # 缺 --path
        (["--json", "status"], "status", ""),  # 缺 <name>
        (["--json", "watch", "--interval", "0.01", "--duration", "1"], "watch", ""),
        (["watch", "--interval", "99", "--duration", "1", "--json"], "watch", ""),
        (["--json", "watch", "--interval", "1", "--duration", "9999"], "watch", ""),
        (["--json", "watch", "--interval", "abc", "--duration", "1"], "watch", ""),
        (["--json", "test", "x", "--state", "not-json", "--home", str(home)], "test", "x"),
        (["--json", "test", "x", "--state", "[1, 2]", "--home", str(home)], "test", "x"),
        (["--json", "init", "bad/name"], "init", "bad/name"),
    ]
    for argv, command, plugin in cases:
        rc, payload = _run_json(capsys, argv)
        assert rc == 1, argv
        _assert_error_object(payload, code="USAGE", command=command, plugin=plugin)


# --- 错误码表驱动（JSON） ----------------------------------------------------


def test_error_codes_table_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """7 个 CLI 可达错误码：固定形状错误对象、stderr 空、退出 1。"""
    home = tmp_path / "home"
    escape_dir = _write_plugin(
        tmp_path / "escape", name="escape", manifest="entry = '../evil.py'\n"
    )
    bad_api_dir = _write_plugin(tmp_path / "bad-api", name="bad-api", api_literal='"2"')
    bad_syntax = tmp_path / "bad-syntax"
    bad_syntax.mkdir()
    (bad_syntax / "plugin.py").write_text("def broken(:\n", encoding="utf-8")
    sha_manifest_dir = _write_plugin(
        tmp_path / "sha-manifest", name="sha-manifest", manifest='sha256 = "deadbeef"\n'
    )
    loose_dir = _write_plugin(tmp_path / "loose", name="loose-plugin")

    cases: list[tuple[list[str], str, str, str]] = [
        (["--json", "inspect", str(escape_dir)], "PATH_ESCAPE", "inspect", ""),
        (["--json", "validate", str(escape_dir)], "PATH_ESCAPE", "validate", ""),
        (["--json", "inspect", str(bad_api_dir)], "API_VERSION", "inspect", ""),
        (["--json", "validate", str(bad_api_dir)], "API_VERSION", "validate", ""),
        (["--json", "inspect", str(bad_syntax)], "VALIDATION", "inspect", ""),
        (["--json", "validate", str(bad_syntax)], "VALIDATION", "validate", ""),
        (["--json", "inspect", str(sha_manifest_dir)], "VALIDATION", "inspect", ""),
        (["--json", "status", "ghost", "--home", str(home)], "NOT_FOUND", "status", "ghost"),
        (["--json", "disable", "ghost", "--home", str(home)], "NOT_FOUND", "disable", "ghost"),
        (["--json", "test", "ghost", "--home", str(home)], "NOT_FOUND", "test", "ghost"),
        (["--json", "enable", "ghost", "--path", str(tmp_path / "missing")], "NOT_FOUND", "enable", "ghost"),
        # 插件存在但未在 allowlist 显式启用 → DISABLED（先 enable）
        (
            ["--json", "reload", "loose-plugin", "--path", str(loose_dir), "--home", str(home)],
            "DISABLED",
            "reload",
            "loose-plugin",
        ),
        (["--json", "reload", "ghost", "--home", str(home)], "NOT_FOUND", "reload", "ghost"),
    ]
    for argv, code, command, plugin in cases:
        rc, payload = _run_json(capsys, argv)
        assert rc == 1, argv
        _assert_error_object(payload, code=code, command=command, plugin=plugin)

    # `--json` 放在子命令之后同样生效。
    rc, payload = _run_json(capsys, ["status", "ghost", "--home", str(home), "--json"])
    assert rc == 1
    _assert_error_object(payload, code="NOT_FOUND", command="status", plugin="ghost")

    # INTEGRITY：enable 后内容漂移，未 --refresh 的 reload / enable / test 均拒绝。
    ok_dir = _write_plugin(tmp_path / "ok", name="ok-plugin", tag="v1")
    rc, enabled = _run_json(
        capsys, ["--json", "enable", "ok-plugin", "--path", str(ok_dir), "--home", str(home)]
    )
    assert rc == 0 and enabled["ok"] is True
    _write_plugin(ok_dir, name="ok-plugin", tag="v2")
    for argv, command, plugin in [
        (["--json", "reload", "ok-plugin", "--home", str(home)], "reload", "ok-plugin"),
        (
            ["--json", "enable", "ok-plugin", "--path", str(ok_dir), "--home", str(home)],
            "enable",
            "ok-plugin",
        ),
        (["--json", "test", "ok-plugin", "--home", str(home)], "test", "ok-plugin"),
    ]:
        rc, payload = _run_json(capsys, argv)
        assert rc == 1
        _assert_error_object(payload, code="INTEGRITY", command=command, plugin=plugin)

    # 显式 --refresh 后重新固化哈希：恢复成功。
    rc, refreshed = _run_json(
        capsys,
        ["--json", "enable", "ok-plugin", "--path", str(ok_dir), "--refresh", "--home", str(home)],
    )
    assert rc == 0
    assert refreshed["status"]["sha256"] == _dir_sha256(ok_dir)


def test_reload_rollback_reports_root_cause_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """坏 api_version 导致 reload 回滚：error.code 是根因 API_VERSION，不是 RELOAD_FAILED。"""
    home = tmp_path / "home"
    plugin_dir = _write_plugin(tmp_path / "rollback", name="rollback-plugin", tag="v1")
    rc, _ = _run_json(
        capsys, ["--json", "enable", "rollback-plugin", "--path", str(plugin_dir), "--home", str(home)]
    )
    assert rc == 0
    old_sha = _dir_sha256(plugin_dir)

    # 内容改为坏 api_version，并手工把 allowlist 哈希固定为新内容（模拟外部固化）。
    _write_plugin(plugin_dir, name="rollback-plugin", api_literal='"2"')
    new_sha = _dir_sha256(plugin_dir)
    allow_path = _allowlist_file(home)
    data = json.loads(allow_path.read_text(encoding="utf-8"))
    data["enabled"]["rollback-plugin"]["sha256"] = new_sha
    allow_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    rc, payload = _run_json(
        capsys, ["--json", "reload", "rollback-plugin", "--home", str(home)]
    )
    assert rc == 1
    _assert_error_object(payload, code="API_VERSION", command="reload", plugin="rollback-plugin")
    details = payload["error"]["details"]
    assert details["state"] == "rolled_back"
    assert details["active_sha256"] != new_sha
    assert old_sha != new_sha


# --- init → inspect → validate → enable → status → list → test 全链 ----------


def test_init_inspect_validate_enable_status_list_test_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    plugin_dir = tmp_path / "echo-plugin"
    marker = tmp_path / "probe.txt"

    # 1) init：默认目录 <cwd>/<name>，生成最小骨架（含中文注释），不执行插件代码。
    rc, payload = _run_json(capsys, ["--json", "init", "echo-plugin"])
    assert rc == 0
    assert payload["ok"] is True and payload["command"] == "init"
    assert payload["plugin"] == "echo-plugin"
    assert Path(payload["path"]) == plugin_dir
    assert payload["files"] == ["plugin.py"]
    assert payload["node_type"] == "echo_plugin"
    source = (plugin_dir / "plugin.py").read_text(encoding="utf-8")
    assert "插件骨架" in source  # 中文注释
    assert not (plugin_dir / "plugin.toml").exists()  # manifest 可选

    # 2) 追加顶层副作用探针：inspect 不得执行，validate 才执行。
    entry = plugin_dir / "plugin.py"
    entry.write_text(source + "\n" + _probe_line(marker), encoding="utf-8")

    rc, inspected = _run_json(capsys, ["--json", "inspect", str(plugin_dir)])
    assert rc == 0
    assert inspected["plugin"] == "echo-plugin"
    info = inspected["info"]
    assert info["dynamic_validated"] is False
    assert info["name"] == "echo-plugin"
    assert info["version"] == "0.1.0"
    assert info["api_version"] == "1"
    assert info["node_names"] == ["echo_plugin"]
    assert info["permissions"] == []
    assert inspected["permissions"] == []
    assert inspected["dependencies"] == []
    assert not marker.exists(), "inspect 不得执行插件顶层代码"

    # validate：执行探针、dynamic_validated=true、不写 allowlist。
    rc, validated = _run_json(capsys, ["--json", "validate", str(plugin_dir)])
    assert rc == 0
    assert validated["info"]["dynamic_validated"] is True
    assert validated["info"]["node_names"] == ["echo_plugin"]
    assert marker.exists(), "validate 是显式授权动作，应执行插件顶层代码"
    rc, before = _run_json(capsys, ["--json", "status", "echo-plugin", "--home", str(home)])
    assert rc == 1
    _assert_error_object(before, code="NOT_FOUND", command="status", plugin="echo-plugin")
    assert not _allowlist_file(home).exists()

    # 3) enable：写 allowlist 并把探针跑起来。
    marker.unlink()
    pinned = _dir_sha256(plugin_dir)
    rc, enabled = _run_json(
        capsys,
        ["--json", "enable", "echo-plugin", "--path", str(plugin_dir), "--home", str(home)],
    )
    assert rc == 0
    status = enabled["status"]
    assert status["state"] == "enabled" and status["enabled"] is True
    assert status["sha256"] == pinned
    assert status["active_sha256"] == pinned
    assert "sync_from_disk" in enabled["host_note"]
    assert marker.exists(), "enable 应执行插件顶层代码"
    assert _allowlist_file(home).is_file()

    # 4) status / list：只读磁盘，不执行插件代码。
    marker.unlink()
    rc, status_payload = _run_json(capsys, ["--json", "status", "echo-plugin", "--home", str(home)])
    assert rc == 0
    assert status_payload["status"]["sha256"] == pinned
    assert status_payload["status"]["path"] == str(plugin_dir.resolve())
    assert not marker.exists(), "status 不得执行插件代码"

    rc, listed = _run_json(capsys, ["--json", "list", "--home", str(home)])
    assert rc == 0
    entries = {item["name"]: item for item in listed["plugins"]}
    assert "echo-plugin" in entries
    listed_entry = entries["echo-plugin"]
    assert listed_entry["in_allowlist"] is True
    assert listed_entry["enabled"] is False  # 独立 CLI 进程未加载内存代际
    assert listed_entry["state"] == "disabled"
    assert listed_entry["sha256"] == pinned
    assert listed_entry["actual_sha256"] == pinned
    assert listed_entry["drift"] is False
    assert listed_entry["metadata"]["name"] == "echo-plugin"
    assert listed_entry["metadata"]["node_names"] == ["echo_plugin"]
    assert listed_entry["metadata"]["dynamic_validated"] is False
    assert not marker.exists(), "list 不得执行插件代码"

    # 5) test：临时隔离 home 下走完整链路，含各引擎输出/耗时。
    rc, tested = _run_json(
        capsys,
        ["--json", "test", "echo-plugin", "--home", str(home), "--state", '{"text": "hi"}'],
    )
    assert rc == 0
    assert tested["plugin"] == "echo-plugin"
    assert tested["node_type"] == "echo_plugin"
    assert tested["sha256"] == pinned
    engines = tested["engines"]
    assert "minigraph" in engines
    minigraph = engines["minigraph"]
    assert minigraph["ok"] is True
    assert minigraph["output"]["echo_plugin"] == "hi"
    assert isinstance(minigraph["elapsed_ms"], (int, float)) and minigraph["elapsed_ms"] >= 0
    if HAS_LANGGRAPH:
        assert "langgraph" in engines
        assert engines["langgraph"]["output"]["echo_plugin"] == "hi"

    # test --node 指定节点、缺省 state 为空对象。
    rc, explicit_node = _run_json(
        capsys,
        [
            "--json",
            "test",
            "echo-plugin",
            "--home",
            str(home),
            "--node",
            "echo_plugin",
            "--state",
            '{"text": "yo"}',
        ],
    )
    assert rc == 0
    assert explicit_node["engines"]["minigraph"]["output"]["echo_plugin"] == "yo"

    rc, default_state = _run_json(capsys, ["--json", "test", "echo-plugin", "--home", str(home)])
    assert rc == 0
    assert default_state["state"] == {}
    assert default_state["engines"]["minigraph"]["output"]["echo_plugin"] == ""

    rc, bad_node = _run_json(
        capsys, ["--json", "test", "echo-plugin", "--home", str(home), "--node", "missing"]
    )
    assert rc == 1
    _assert_error_object(bad_node, code="VALIDATION", command="test", plugin="echo-plugin")
    assert bad_node["error"]["details"]["available"] == ["echo_plugin"]


def test_init_manifest_and_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / "custom-dir"
    rc, payload = _run_json(capsys, ["--json", "init", "demo-plugin", "--path", str(target), "--manifest"])
    assert rc == 0
    assert payload["files"] == ["plugin.py", "plugin.toml"]
    manifest = (target / "plugin.toml").read_text(encoding="utf-8")
    assert 'name = "demo-plugin"' in manifest
    assert "sha256 =" not in manifest
    assert "禁止写 sha256" in manifest  # 中文注释

    # 骨架 + manifest 静态/动态校验一致通过。
    rc, inspected = _run_json(capsys, ["--json", "inspect", str(target)])
    assert rc == 0
    assert inspected["info"]["name"] == "demo-plugin"
    rc, validated = _run_json(capsys, ["--json", "validate", str(target)])
    assert rc == 0
    assert validated["info"]["dynamic_validated"] is True

    # 目标已存在骨架：拒绝覆盖（VALIDATION）。
    rc, exists_err = _run_json(capsys, ["--json", "init", "demo-plugin", "--path", str(target)])
    assert rc == 1
    _assert_error_object(exists_err, code="VALIDATION", command="init", plugin="demo-plugin")

    # 目标路径是文件：VALIDATION。
    file_target = tmp_path / "not-a-dir"
    file_target.write_text("x", encoding="utf-8")
    rc, file_err = _run_json(capsys, ["--json", "init", "x-plugin", "--path", str(file_target)])
    assert rc == 1
    _assert_error_object(file_err, code="VALIDATION", command="init", plugin="x-plugin")


def test_unknown_manifest_field_warning_goes_to_payload_not_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin_dir = _write_plugin(
        tmp_path / "warned", name="warned", manifest="mystery_field = 1\n"
    )
    rc, payload = _run_json(capsys, ["--json", "inspect", str(plugin_dir)])
    assert rc == 0
    assert payload["info"]["name"] == "warned"
    assert payload["warnings"] and any("未知字段" in item for item in payload["warnings"])


# --- 文本模式契约 ------------------------------------------------------------


def test_text_mode_success_and_error_contract(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    plugin_dir = tmp_path / "text-plugin"

    # 错误：stderr 有原因，stdout 为空，退出 1。
    rc, out, err = _run(capsys, ["status", "ghost-plugin", "--home", str(home)])
    assert rc == 1
    assert out == ""
    assert "NOT_FOUND" in err and "ghost-plugin" in err

    # 同样的错误加 --json：stdout 单对象，stderr 空，退出码不变。
    rc, payload = _run_json(capsys, ["status", "ghost-plugin", "--home", str(home), "--json"])
    assert rc == 1
    _assert_error_object(payload, code="NOT_FOUND", command="status", plugin="ghost-plugin")

    # 成功：stdout 人类文本，stderr 空，退出 0。
    rc, out, err = _run(capsys, ["init", "text-plugin", "--path", str(plugin_dir)])
    assert rc == 0 and err == ""
    assert "init: ok" in out and "text-plugin" in out

    rc, out, err = _run(capsys, ["inspect", str(plugin_dir)])
    assert rc == 0 and err == ""
    assert "inspect: ok" in out and "dynamic_validated: false" in out

    rc, out, err = _run(
        capsys, ["enable", "text-plugin", "--path", str(plugin_dir), "--home", str(home)]
    )
    assert rc == 0 and err == ""
    assert "enable: ok" in out and "text-plugin" in out
    assert "sync_from_disk" in out

    rc, out, err = _run(capsys, ["status", "text-plugin", "--home", str(home)])
    assert rc == 0 and err == ""
    assert "status: ok" in out and "text-plugin" in out and _dir_sha256(plugin_dir) in out

    rc, out, err = _run(capsys, ["list", "--home", str(home)])
    assert rc == 0 and err == ""
    assert "list: ok" in out and "text-plugin" in out

    rc, out, err = _run(capsys, ["test", "text-plugin", "--home", str(home)])
    assert rc == 0 and err == ""
    assert "test: ok" in out and "minigraph" in out


# --- list 发现（LOOP_PLUGIN_PATHS + <home>/<app_dir>/plugins/） -------------


def test_list_discovers_env_and_home_roots_without_executing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    env_root_a = tmp_path / "env-a"
    env_root_b = tmp_path / "env-b"
    marker = tmp_path / "env-probe.txt"
    loose = _write_plugin(
        env_root_a / "loose-plugin",
        name="loose-plugin",
        version="0.2.0",
        node_type="loose",
        extra_top=_probe_line(marker),
    )
    _write_plugin(env_root_b / "second-plugin", name="second-plugin", node_type="second")
    home_plugin = _write_plugin(
        home / HOME_SUBDIR / "plugins" / "home-plugin", name="home-plugin", node_type="home"
    )
    broken = home / HOME_SUBDIR / "plugins" / "broken-plugin"
    broken.mkdir(parents=True)
    (broken / "plugin.py").write_text("PLUGIN = (\n", encoding="utf-8")
    monkeypatch.setenv("LOOP_PLUGIN_PATHS", os.pathsep.join([str(env_root_a), str(env_root_b)]))

    rc, payload = _run_json(capsys, ["--json", "list", "--home", str(home)])
    assert rc == 0
    entries = {item["name"]: item for item in payload["plugins"]}
    assert {"loose-plugin", "second-plugin", "home-plugin"}.issubset(entries)
    for name in ("loose-plugin", "second-plugin", "home-plugin"):
        entry = entries[name]
        assert entry["in_allowlist"] is False
        assert entry["enabled"] is False
        assert entry["sha256"] is None
        assert entry["drift"] is None
        assert entry["metadata"]["name"] == name
        assert entry["metadata"]["dynamic_validated"] is False
    assert entries["loose-plugin"]["metadata"]["version"] == "0.2.0"
    assert entries["loose-plugin"]["metadata"]["node_names"] == ["loose"]
    assert entries["loose-plugin"]["path"] == str(loose)
    assert entries["home-plugin"]["path"] == str(home_plugin)
    roots = [Path(root) for root in payload["discovery_roots"]]
    assert home / HOME_SUBDIR / "plugins" in roots
    assert env_root_a in roots and env_root_b in roots

    # 语法坏掉的候选以条目错误呈现（不终止 list），且整个 list 不执行插件代码。
    broken_items = entries.get("broken-plugin")
    assert broken_items is not None
    assert broken_items["in_allowlist"] is False
    assert broken_items["candidates"][0]["ok"] is False
    assert broken_items["candidates"][0]["error"]["code"] == "VALIDATION"
    assert not marker.exists()


def test_list_drift_marker_and_no_execution(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    marker = tmp_path / "list-probe.txt"
    plugin_dir = _write_plugin(
        tmp_path / "drift-plugin",
        name="drift-plugin",
        tag="v1",
        extra_top=_probe_line(marker),
    )
    rc, _ = _run_json(
        capsys, ["--json", "enable", "drift-plugin", "--path", str(plugin_dir), "--home", str(home)]
    )
    assert rc == 0
    marker.unlink()

    _write_plugin(plugin_dir, name="drift-plugin", tag="v2", extra_top=_probe_line(marker))
    rc, payload = _run_json(capsys, ["--json", "list", "--home", str(home)])
    assert rc == 0
    entry = {item["name"]: item for item in payload["plugins"]}["drift-plugin"]
    assert entry["in_allowlist"] is True
    assert entry["drift"] is True
    assert entry["sha256"] != entry["actual_sha256"]
    assert entry["actual_sha256"] == _dir_sha256(plugin_dir)
    assert not marker.exists(), "list 漂移检查不得执行插件代码"


def test_list_allowlist_metadata_never_falls_back_to_other_path_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """allowlist 条目 pinned 读取/解析失败：metadata=None + drift=True + error.code，
    绝不回显别处同名发现候选的 metadata。"""
    env_root = tmp_path / "discovery-b"
    b_marker = tmp_path / "list-other-path-probe.txt"
    _write_plugin(
        env_root / "dup-broken",
        name="dup-broken",
        version="9.9.9",
        node_type="from_b_broken",
        tag="from-b",
        extra_top=_probe_line(b_marker),
    )
    _write_plugin(
        env_root / "dup-missing",
        name="dup-missing",
        version="8.8.8",
        node_type="from_b_missing",
        tag="from-b",
    )
    monkeypatch.setenv("LOOP_PLUGIN_PATHS", str(env_root))

    # 1) allowlist 路径 A 的 pinned 内容静态解析失败（语法损坏）。
    home_broken = tmp_path / "home-broken"
    dir_broken = _write_plugin(
        tmp_path / "allow-a-broken" / "dup-broken", name="dup-broken", tag="a1"
    )
    rc, _ = _run_json(
        capsys,
        [
            "--json",
            "enable",
            "dup-broken",
            "--path",
            str(dir_broken),
            "--home",
            str(home_broken),
        ],
    )
    assert rc == 0
    (dir_broken / "plugin.py").write_text("PLUGIN = (\n", encoding="utf-8")

    rc, payload = _run_json(capsys, ["--json", "list", "--home", str(home_broken)])
    assert rc == 0
    entry = {item["name"]: item for item in payload["plugins"]}["dup-broken"]
    assert entry["in_allowlist"] is True
    assert entry["path"] == str(dir_broken.resolve())
    assert entry["drift"] is True
    assert entry["metadata"] is None
    assert entry["error"]["code"] == "VALIDATION"
    # 发现路径 B 的同名候选仍只出现在 candidates 中，不污染 allowlist 行。
    assert entry["candidates"][0]["metadata"]["version"] == "9.9.9"
    assert "9.9.9" not in json.dumps(entry["metadata"])
    assert not b_marker.exists(), "list 不得执行发现候选代码"

    # 2) allowlist 路径 A 的 pinned 内容不可读（入口目录消失）。
    home_missing = tmp_path / "home-missing"
    dir_missing = _write_plugin(
        tmp_path / "allow-a-missing" / "dup-missing", name="dup-missing", tag="a1"
    )
    rc, _ = _run_json(
        capsys,
        [
            "--json",
            "enable",
            "dup-missing",
            "--path",
            str(dir_missing),
            "--home",
            str(home_missing),
        ],
    )
    assert rc == 0
    (dir_missing / "plugin.py").unlink()
    dir_missing.rmdir()

    rc, payload = _run_json(capsys, ["--json", "list", "--home", str(home_missing)])
    assert rc == 0
    entry = {item["name"]: item for item in payload["plugins"]}["dup-missing"]
    assert entry["in_allowlist"] is True
    assert entry["path"] == str(dir_missing.resolve())
    assert entry["drift"] is True
    assert entry["metadata"] is None
    assert entry["error"]["code"] == "NOT_FOUND"
    assert entry["candidates"][0]["metadata"]["version"] == "8.8.8"
    assert "8.8.8" not in json.dumps(entry["metadata"])


# --- enable / disable / reload 磁盘控制面分离 --------------------------------


def test_enable_disable_reload_refresh_control_plane(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    plugin_dir = _write_plugin(tmp_path / "ctrl-plugin", name="ctrl-plugin", tag="v1")
    pinned_v1 = _dir_sha256(plugin_dir)

    rc, enabled = _run_json(
        capsys,
        ["--json", "enable", "ctrl-plugin", "--path", str(plugin_dir), "--home", str(home)],
    )
    assert rc == 0
    assert enabled["status"]["sha256"] == pinned_v1
    allow_data = json.loads(_allowlist_file(home).read_text(encoding="utf-8"))
    assert allow_data["enabled"]["ctrl-plugin"]["sha256"] == pinned_v1

    # 未改动内容时 reload 成功，哈希不变。
    rc, reloaded = _run_json(capsys, ["--json", "reload", "ctrl-plugin", "--home", str(home)])
    assert rc == 0
    assert reloaded["status"]["state"] == "enabled"
    assert reloaded["status"]["sha256"] == pinned_v1
    assert "sync_from_disk" in reloaded["host_note"]

    # disable：移除 allowlist 条目。
    rc, disabled = _run_json(capsys, ["--json", "disable", "ctrl-plugin", "--home", str(home)])
    assert rc == 0
    assert disabled["status"]["state"] == "disabled"
    assert disabled["status"]["enabled"] is False
    assert json.loads(_allowlist_file(home).read_text(encoding="utf-8"))["enabled"] == {}
    rc, missing = _run_json(capsys, ["--json", "status", "ctrl-plugin", "--home", str(home)])
    assert rc == 1
    _assert_error_object(missing, code="NOT_FOUND", command="status", plugin="ctrl-plugin")

    # 重新 enable 后改内容：reload --refresh 重新固化磁盘 allowlist。
    rc, _ = _run_json(
        capsys,
        ["--json", "enable", "ctrl-plugin", "--path", str(plugin_dir), "--home", str(home)],
    )
    assert rc == 0
    _write_plugin(plugin_dir, name="ctrl-plugin", tag="v2")
    pinned_v2 = _dir_sha256(plugin_dir)
    assert pinned_v2 != pinned_v1

    rc, refreshed = _run_json(
        capsys, ["--json", "reload", "ctrl-plugin", "--refresh", "--home", str(home)]
    )
    assert rc == 0
    assert refreshed["status"]["state"] == "enabled"
    assert refreshed["status"]["sha256"] == pinned_v2
    allow_data = json.loads(_allowlist_file(home).read_text(encoding="utf-8"))
    assert allow_data["enabled"]["ctrl-plugin"]["sha256"] == pinned_v2

    # CLI 只写磁盘：宿主需要 sync_from_disk() 才应用新代际。
    host = PluginManager(home)
    sync_result = host.sync_from_disk()
    assert "ctrl-plugin" in sync_result.applied
    snapshot = host.compose_registry()
    dag = DagSpec.from_dict(
        {
            "schema_version": 1,
            "entry": "n1",
            "nodes": [{"id": "n1", "type": "echo"}],
        }
    )
    compiled = compile_graph(build_graph(dag, snapshot), max_steps=10, engine="minigraph")
    assert compiled.invoke({"text": "x"})["echo"] == "x:v2"

    # reload --path 覆盖插件路径并 --refresh 重新固化。
    alt_dir = _write_plugin(tmp_path / "ctrl-alt", name="ctrl-plugin", tag="v3")
    rc, alt = _run_json(
        capsys,
        [
            "--json",
            "reload",
            "ctrl-plugin",
            "--path",
            str(alt_dir),
            "--refresh",
            "--home",
            str(home),
        ],
    )
    assert rc == 0
    assert alt["status"]["sha256"] == _dir_sha256(alt_dir)
    allow_data = json.loads(_allowlist_file(home).read_text(encoding="utf-8"))
    assert allow_data["enabled"]["ctrl-plugin"]["path"] == str(alt_dir.resolve())
    assert allow_data["enabled"]["ctrl-plugin"]["sha256"] == _dir_sha256(alt_dir)

    # reload --refresh 对不存在名字：NOT_FOUND。
    rc, unknown = _run_json(
        capsys, ["--json", "reload", "ghost", "--refresh", "--home", str(home)]
    )
    assert rc == 1
    _assert_error_object(unknown, code="NOT_FOUND", command="reload", plugin="ghost")


# --- test 命令隔离 -----------------------------------------------------------


def test_test_command_uses_isolated_home_and_path_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    marker = tmp_path / "iso-probe.txt"
    plugin_dir = _write_plugin(
        tmp_path / "iso-plugin",
        name="iso-plugin",
        node_type="iso",
        extra_top=_probe_line(marker),
    )
    rc, payload = _run_json(
        capsys,
        [
            "--json",
            "test",
            "iso-plugin",
            "--path",
            str(plugin_dir),
            "--state",
            '{"text": "abc"}',
        ],
    )
    assert rc == 0
    assert payload["engines"]["minigraph"]["output"]["iso"] == "abc:v1"
    assert marker.exists(), "test 会执行插件代码"
    # 真实 home 不被写入 allowlist（临时隔离 home 承接 enable）。
    assert not _allowlist_file(home).exists()


# --- watch：磁盘观察，不执行插件代码 -----------------------------------------


def _parse_ndjson(out: str) -> list[dict[str, Any]]:
    lines = [line for line in out.splitlines() if line.strip()]
    assert lines, "watch 必须输出至少一行 NDJSON"
    return [json.loads(line) for line in lines]


def _assert_event_envelope(events: list[dict[str, Any]]) -> None:
    assert events, "事件流不能为空"
    for index, event in enumerate(events, start=1):
        assert event["seq"] == index
        assert event["source"] == "cli"
        assert isinstance(event["ts"], str) and event["ts"].endswith("Z")
        assert event["event"] in {"unchanged", "disk_changed", "disk_error", "done"}


def test_watch_disk_observation_does_not_execute_and_emits_ndjson(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    probe_marker = tmp_path / "watch-probe.txt"
    late_marker = tmp_path / "watch-late-probe.txt"
    plugin_dir = _write_plugin(
        tmp_path / "watched-plugin",
        name="watched-plugin",
        tag="v1",
        extra_top=_probe_line(probe_marker),
    )
    rc, _ = _run_json(
        capsys,
        ["--json", "enable", "watched-plugin", "--path", str(plugin_dir), "--home", str(home)],
    )
    assert rc == 0
    probe_marker.unlink()
    plugins_root = home / HOME_SUBDIR / "plugins"
    plugins_root.mkdir(parents=True, exist_ok=True)

    def _mutate() -> None:
        late = plugins_root / "late-plugin"
        late.mkdir(parents=True, exist_ok=True)
        _write_plugin(
            late,
            name="late-plugin",
            node_type="late",
            extra_top=_probe_line(late_marker),
        )

    timer = threading.Timer(0.05, _mutate)
    timer.start()
    try:
        rc, out, err = _run(
            capsys,
            [
                "watch",
                "--interval",
                "0.1",
                "--duration",
                "0.5",
                "--home",
                str(home),
                "--json",
            ],
        )
    finally:
        timer.join(timeout=5)

    assert rc == 0
    assert err == ""
    events = _parse_ndjson(out)
    _assert_event_envelope(events)
    changed_events = [event for event in events if event["event"] == "disk_changed"]
    assert any(event["changed"] == ["late-plugin"] for event in changed_events), events
    done = events[-1]
    assert done["event"] == "done"
    assert done["ok"] is True
    assert "reason" not in done
    assert done["count"] == len(events) - 1
    assert isinstance(done["duration"], (int, float)) and done["duration"] >= 0
    assert not probe_marker.exists(), "watch 不得执行 allowlist 插件代码"
    assert not late_marker.exists(), "watch 不得执行发现候选的插件代码"


def test_watch_disk_error_validation_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    allow_path = _allowlist_file(home)
    allow_path.parent.mkdir(parents=True, exist_ok=True)
    allow_path.write_text("{not valid json", encoding="utf-8")

    rc, out, err = _run(
        capsys, ["watch", "--interval", "0.1", "--duration", "0.2", "--home", str(home)]
    )
    assert rc == 1
    assert err == ""
    events = _parse_ndjson(out)
    _assert_event_envelope(events)
    assert events[0]["event"] == "disk_error"
    assert events[0]["code"] == "VALIDATION"
    assert events[0]["message"]
    done = events[-1]
    assert done["event"] == "done"
    assert done["ok"] is False
    assert done["reason"] == "VALIDATION"
    assert done["count"] == len(events) - 1


def test_watch_disk_error_integrity_exits_1_and_does_not_execute(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    marker = tmp_path / "drift-watch-probe.txt"
    plugin_dir = _write_plugin(
        tmp_path / "watch-drift",
        name="watch-drift",
        tag="v1",
        extra_top=_probe_line(marker),
    )
    rc, _ = _run_json(
        capsys, ["--json", "enable", "watch-drift", "--path", str(plugin_dir), "--home", str(home)]
    )
    assert rc == 0
    marker.unlink()
    _write_plugin(
        plugin_dir, name="watch-drift", tag="v2", extra_top=_probe_line(marker)
    )

    rc, out, err = _run(
        capsys,
        ["watch", "--interval", "0.1", "--duration", "0.2", "--home", str(home), "--json"],
    )
    assert rc == 1
    assert err == ""
    events = _parse_ndjson(out)
    _assert_event_envelope(events)
    assert events[0]["event"] == "disk_error"
    assert events[0]["code"] == "INTEGRITY"
    assert events[0]["message"]
    done = events[-1]
    assert done["event"] == "done"
    assert done["ok"] is False
    assert done["reason"] == "INTEGRITY"
    assert done["count"] == 1
    assert not marker.exists(), "watch 发现漂移时也只读静态信息，不执行插件代码"


def test_watch_usage_error_json_is_single_object(
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc, payload = _run_json(
        capsys, ["--json", "watch", "--interval", "0.05", "--duration", "1"]
    )
    assert rc == 1
    _assert_error_object(payload, code="USAGE", command="watch", plugin="")


# --- `python -m loop_graph_core.plugins` 入口 ---------------------------------


def test_module_entry_subprocess(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    plugin_dir = _write_plugin(tmp_path / "sub-plugin", name="sub-plugin", node_type="sub")
    assert plugin_dir.is_dir()
    home = tmp_path / "home"

    env = dict(os.environ)
    ok_proc = subprocess.run(
        [sys.executable, "-m", "loop_graph_core.plugins", "inspect", str(plugin_dir), "--json"],
        capture_output=True,
        check=False,
        env=env,
        timeout=60,
    )
    assert ok_proc.returncode == 0, ok_proc.stderr
    assert ok_proc.stderr == b""
    ok_payload = json.loads(ok_proc.stdout.decode("utf-8"))
    assert ok_payload["ok"] is True
    assert ok_payload["info"]["name"] == "sub-plugin"

    err_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "loop_graph_core.plugins",
            "status",
            "ghost",
            "--home",
            str(home),
            "--json",
        ],
        capture_output=True,
        check=False,
        env=env,
        timeout=60,
    )
    assert err_proc.returncode == 1
    assert err_proc.stderr == b""
    err_payload = json.loads(err_proc.stdout.decode("utf-8"))
    _assert_error_object(err_payload, code="NOT_FOUND", command="status", plugin="ghost")

    text_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "loop_graph_core.plugins",
            "status",
            "ghost",
            "--home",
            str(home),
        ],
        capture_output=True,
        check=False,
        env=env,
        timeout=60,
    )
    assert text_proc.returncode == 1
    assert text_proc.stdout == b""
    assert b"NOT_FOUND" in text_proc.stderr


# --- P1/P2 修复：哈希前置校验 / 错误码封闭裁决 / status 静态 metadata ------

STABLE_ERROR_CODES = {
    "USAGE",
    "PATH_ESCAPE",
    "INTEGRITY",
    "API_VERSION",
    "VALIDATION",
    "NOT_FOUND",
    "DISABLED",
    "RELOAD_FAILED",
    "SUPERSEDED",
}


def test_test_command_checks_pinned_hash_before_executing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """无 `--path` 的 test 先比对 allowlist 哈希；漂移后绝不执行，未漂移执行 pinned 版本。"""
    home = tmp_path / "home"
    pinned_marker = tmp_path / "pinned-probe.txt"
    tampered_marker = tmp_path / "tampered-probe.txt"
    plugin_dir = _write_plugin(
        tmp_path / "pinned-test",
        name="pinned-test",
        tag="v1",
        extra_top=_probe_line(pinned_marker),
    )
    rc, _ = _run_json(
        capsys,
        ["--json", "enable", "pinned-test", "--path", str(plugin_dir), "--home", str(home)],
    )
    assert rc == 0
    pinned = _dir_sha256(plugin_dir)
    pinned_marker.unlink()

    # 未漂移：执行的是 allowlist 固定的 pinned 版本。
    rc, payload = _run_json(
        capsys,
        [
            "--json",
            "test",
            "pinned-test",
            "--home",
            str(home),
            "--state",
            '{"text": "hi"}',
        ],
    )
    assert rc == 0
    assert payload["sha256"] == pinned
    assert payload["engines"]["minigraph"]["output"]["echo"] == "hi:v1"
    assert pinned_marker.exists(), "未漂移时 test 应执行 pinned 版本"

    # enable 后在顶层加入文件探针并改内容：test 必须先报 INTEGRITY，探针不得触发。
    pinned_marker.unlink()
    _write_plugin(
        plugin_dir,
        name="pinned-test",
        tag="v2",
        extra_top=_probe_line(tampered_marker),
    )
    assert _dir_sha256(plugin_dir) != pinned
    rc, drifted = _run_json(
        capsys, ["--json", "test", "pinned-test", "--home", str(home)]
    )
    assert rc == 1
    _assert_error_object(drifted, code="INTEGRITY", command="test", plugin="pinned-test")
    assert not tampered_marker.exists(), "test 不得在执行前放过哈希漂移的插件代码"
    assert not pinned_marker.exists()


def test_status_reports_static_metadata_and_drift_without_executing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """status 回显静态 PluginInfo / pinned 与 actual 哈希 / drift，且不执行探针。"""
    home = tmp_path / "home"
    marker = tmp_path / "status-probe.txt"
    plugin_dir = _write_plugin(
        tmp_path / "status-plugin",
        name="status-plugin",
        tag="v1",
        extra_top=_probe_line(marker),
    )
    rc, _ = _run_json(
        capsys,
        ["--json", "enable", "status-plugin", "--path", str(plugin_dir), "--home", str(home)],
    )
    assert rc == 0
    pinned = _dir_sha256(plugin_dir)
    marker.unlink()

    rc, payload = _run_json(
        capsys, ["--json", "status", "status-plugin", "--home", str(home)]
    )
    assert rc == 0
    assert payload["status"]["sha256"] == pinned
    assert payload["allowlist"] == {"path": str(plugin_dir.resolve()), "sha256": pinned}
    assert payload["sha256"] == pinned
    assert payload["actual_sha256"] == pinned
    assert payload["drift"] is False
    info = payload["info"]
    assert info["name"] == "status-plugin"
    assert info["version"] == "0.1.0"
    assert info["api_version"] == "1"
    assert info["entry"] == "plugin.py"
    assert info["node_names"] == ["echo"]
    assert info["permissions"] == []
    assert info["dynamic_validated"] is False
    assert payload["permissions"] == []
    assert not marker.exists(), "status 不得执行插件代码"

    # 内容漂移：status 仍只读静态信息，actual/pinned 不同、drift=true、不执行探针。
    _write_plugin(
        plugin_dir,
        name="status-plugin",
        tag="v2",
        extra_top=_probe_line(marker),
    )
    drifted_sha = _dir_sha256(plugin_dir)
    rc, drifted = _run_json(
        capsys, ["--json", "status", "status-plugin", "--home", str(home)]
    )
    assert rc == 0
    assert drifted["drift"] is True
    assert drifted["sha256"] == pinned
    assert drifted["actual_sha256"] == drifted_sha
    assert drifted_sha != pinned
    assert drifted["info"]["dynamic_validated"] is False
    assert not marker.exists(), "status 发现漂移时也不得执行插件代码"


def test_error_priority_combinations_and_closed_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """组合错误按根因优先级裁决，且输出码始终封闭在 ADR §7.3 的 9 码内。"""
    assert set(cli.ERROR_CODE_PRIORITY) == STABLE_ERROR_CODES
    assert tuple(cli.ERROR_CODE_PRIORITY) == (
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
    payloads: list[dict[str, Any]] = []

    # 1) manifest 同时含禁用 sha256 + 非法 api_version → 根因 API_VERSION 优先。
    combined_dir = _write_plugin(
        tmp_path / "combined-manifest",
        name="combined-manifest",
        manifest='sha256 = "deadbeef"\napi_version = "2"\n',
    )
    rc, combined = _run_json(capsys, ["--json", "inspect", str(combined_dir)])
    assert rc == 1
    _assert_error_object(combined, code="API_VERSION", command="inspect", plugin="")
    assert "VALIDATION" in combined["error"]["details"].get("additional", [])
    payloads.append(combined)

    # 2) allowlist 哈希匹配但插件静态语法失败 → VALIDATION（不是 INTEGRITY）。
    broken_home = tmp_path / "home-broken"
    broken_dir = tmp_path / "broken-plugin"
    broken_dir.mkdir()
    (broken_dir / "plugin.py").write_text("def broken(:\n", encoding="utf-8")
    allow_path = _allowlist_file(broken_home)
    allow_path.parent.mkdir(parents=True, exist_ok=True)
    allow_path.write_text(
        json.dumps(
            {
                "version": 1,
                "enabled": {
                    "broken-plugin": {
                        "path": str(broken_dir.resolve()),
                        "sha256": _dir_sha256(broken_dir),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    rc, syntax_payload = _run_json(
        capsys, ["--json", "test", "broken-plugin", "--home", str(broken_home)]
    )
    assert rc == 1
    _assert_error_object(
        syntax_payload, code="VALIDATION", command="test", plugin="broken-plugin"
    )
    payloads.append(syntax_payload)

    # 3) 仅哈希不匹配 → INTEGRITY。
    mismatch_home = tmp_path / "home-mismatch"
    mismatch_dir = _write_plugin(tmp_path / "mismatch-plugin", name="mismatch-plugin", tag="v1")
    rc, _ = _run_json(
        capsys,
        [
            "--json",
            "enable",
            "mismatch-plugin",
            "--path",
            str(mismatch_dir),
            "--home",
            str(mismatch_home),
        ],
    )
    assert rc == 0
    _write_plugin(mismatch_dir, name="mismatch-plugin", tag="v2")
    rc, mismatch_payload = _run_json(
        capsys, ["--json", "test", "mismatch-plugin", "--home", str(mismatch_home)]
    )
    assert rc == 1
    _assert_error_object(
        mismatch_payload, code="INTEGRITY", command="test", plugin="mismatch-plugin"
    )
    payloads.append(mismatch_payload)

    # 4) 插件顶层抛未知 code → 归一 VALIDATION，原始值放入 details.additional。
    unknown_dir = tmp_path / "unknown-code"
    unknown_dir.mkdir()
    (unknown_dir / "plugin.py").write_text(
        "from loop_graph_core.plugins import Plugin, PluginError\n"
        "raise PluginError('MYSTERY', 'boom')\n"
        "PLUGIN = Plugin(name='unknown-code', version='0.1.0')\n",
        encoding="utf-8",
    )
    rc, unknown_payload = _run_json(
        capsys, ["--json", "validate", str(unknown_dir)]
    )
    assert rc == 1
    _assert_error_object(unknown_payload, code="VALIDATION", command="validate", plugin="")
    assert "MYSTERY" in unknown_payload["error"]["details"]["additional"]
    payloads.append(unknown_payload)

    # 5) 异常携带多候选码（主码 VALIDATION + 次级 API_VERSION）→ 按优先级取 API_VERSION。
    combo_dir = tmp_path / "combo-code"
    combo_dir.mkdir()
    (combo_dir / "plugin.py").write_text(
        "from loop_graph_core.plugins import Plugin, PluginError\n"
        "raise PluginError('VALIDATION', 'combo', details={'additional': ['API_VERSION']})\n"
        "PLUGIN = Plugin(name='combo-code', version='0.1.0')\n",
        encoding="utf-8",
    )
    rc, combo_payload = _run_json(capsys, ["--json", "validate", str(combo_dir)])
    assert rc == 1
    _assert_error_object(combo_payload, code="API_VERSION", command="validate", plugin="")
    assert "VALIDATION" in combo_payload["error"]["details"]["additional"]
    assert "API_VERSION" not in combo_payload["error"]["details"]["additional"]
    payloads.append(combo_payload)

    for payload in payloads:
        assert payload["error"]["code"] in STABLE_ERROR_CODES


def test_watch_static_parse_failure_is_validation_not_integrity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """哈希匹配但静态解析失败：watch 报 disk_error VALIDATION，不包装成 INTEGRITY。"""
    home = tmp_path / "home"
    marker = tmp_path / "watch-syntax-probe.txt"
    broken_dir = tmp_path / "syntax-watch"
    broken_dir.mkdir()
    (broken_dir / "plugin.py").write_text(
        _probe_line(marker) + "def broken(:\n", encoding="utf-8"
    )
    sha = _dir_sha256(broken_dir)
    allow_path = _allowlist_file(home)
    allow_path.parent.mkdir(parents=True, exist_ok=True)
    allow_path.write_text(
        json.dumps(
            {
                "version": 1,
                "enabled": {
                    "syntax-watch": {
                        "path": str(broken_dir.resolve()),
                        "sha256": sha,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    rc, out, err = _run(
        capsys,
        ["watch", "--interval", "0.1", "--duration", "0.2", "--home", str(home), "--json"],
    )
    assert rc == 1
    assert err == ""
    events = _parse_ndjson(out)
    _assert_event_envelope(events)
    assert events[0]["event"] == "disk_error"
    assert events[0]["code"] == "VALIDATION"
    assert events[-1]["event"] == "done"
    assert events[-1]["ok"] is False
    assert events[-1]["reason"] == "VALIDATION"
    assert not marker.exists(), "watch 静态解析失败也不得执行插件代码"


def test_watch_manifest_error_is_validation_when_hash_matches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """哈希已匹配但 plugin.toml 非法：watch 报 VALIDATION，绝不包装成 INTEGRITY。"""
    home = tmp_path / "home"
    marker = tmp_path / "watch-manifest-probe.txt"
    plugin_dir = _write_plugin(
        tmp_path / "watch-bad-manifest",
        name="watch-bad-manifest",
        manifest="name = 'unterminated\n",
        extra_top=_probe_line(marker),
    )
    sha = _dir_sha256(plugin_dir)
    allow_path = _allowlist_file(home)
    allow_path.parent.mkdir(parents=True, exist_ok=True)
    allow_path.write_text(
        json.dumps(
            {
                "version": 1,
                "enabled": {
                    "watch-bad-manifest": {
                        "path": str(plugin_dir.resolve()),
                        "sha256": sha,
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    rc, out, err = _run(
        capsys,
        ["watch", "--interval", "0.1", "--duration", "0.2", "--home", str(home), "--json"],
    )
    assert rc == 1
    assert err == ""
    events = _parse_ndjson(out)
    _assert_event_envelope(events)
    assert events[0]["event"] == "disk_error"
    assert events[0]["code"] == "VALIDATION"
    assert events[-1]["event"] == "done"
    assert events[-1]["ok"] is False
    assert events[-1]["reason"] == "VALIDATION"
    assert not marker.exists(), "watch 解析非法 manifest 也不得执行插件代码"


def test_watch_integrity_takes_priority_over_invalid_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """内容漂移且 manifest 非法：watch 先报 INTEGRITY（哈希优先级）。"""
    home = tmp_path / "home"
    marker = tmp_path / "watch-drift-manifest-probe.txt"
    plugin_dir = _write_plugin(tmp_path / "watch-drift-manifest", name="watch-drift-manifest")
    rc, _ = _run_json(
        capsys,
        [
            "--json",
            "enable",
            "watch-drift-manifest",
            "--path",
            str(plugin_dir),
            "--home",
            str(home),
        ],
    )
    assert rc == 0
    _write_plugin(
        plugin_dir,
        name="watch-drift-manifest",
        tag="v2",
        manifest="name = 'unterminated\n",
        extra_top=_probe_line(marker),
    )

    rc, out, err = _run(
        capsys,
        ["watch", "--interval", "0.1", "--duration", "0.2", "--home", str(home), "--json"],
    )
    assert rc == 1
    assert err == ""
    events = _parse_ndjson(out)
    _assert_event_envelope(events)
    assert events[0]["event"] == "disk_error"
    assert events[0]["code"] == "INTEGRITY"
    assert events[-1]["reason"] == "INTEGRITY"
    assert not marker.exists(), "watch 发现漂移后不得执行插件代码"


def test_test_command_integrity_priority_over_invalid_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """test：内容漂移且 manifest 非法时先报 INTEGRITY，探针不触发。"""
    home = tmp_path / "home"
    drifted_marker = tmp_path / "test-drift-manifest-probe.txt"
    valid_marker = tmp_path / "test-valid-manifest-probe.txt"
    plugin_dir = _write_plugin(tmp_path / "test-manifest-order", name="test-manifest-order")
    rc, _ = _run_json(
        capsys,
        [
            "--json",
            "enable",
            "test-manifest-order",
            "--path",
            str(plugin_dir),
            "--home",
            str(home),
        ],
    )
    assert rc == 0

    # 1) 内容漂移 + manifest 非法：哈希不匹配优先，先报 INTEGRITY 且不执行。
    _write_plugin(
        plugin_dir,
        name="test-manifest-order",
        tag="v2",
        manifest="name = 'unterminated\n",
        extra_top=_probe_line(drifted_marker),
    )
    rc, drifted = _run_json(
        capsys, ["--json", "test", "test-manifest-order", "--home", str(home)]
    )
    assert rc == 1
    _assert_error_object(
        drifted, code="INTEGRITY", command="test", plugin="test-manifest-order"
    )
    assert not drifted_marker.exists(), "哈希不匹配时绝不执行插件代码"

    # 2) allowlist 哈希匹配但 manifest 非法：报 VALIDATION/API_VERSION，而非 INTEGRITY。
    other_home = tmp_path / "home-invalid-manifest"
    bad_dir = _write_plugin(
        tmp_path / "test-bad-manifest",
        name="test-bad-manifest",
        manifest="name = 'unterminated\n",
        extra_top=_probe_line(valid_marker),
    )
    allow_path = _allowlist_file(other_home)
    allow_path.parent.mkdir(parents=True, exist_ok=True)
    allow_path.write_text(
        json.dumps(
            {
                "version": 1,
                "enabled": {
                    "test-bad-manifest": {
                        "path": str(bad_dir.resolve()),
                        "sha256": _dir_sha256(bad_dir),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    rc, invalid = _run_json(
        capsys, ["--json", "test", "test-bad-manifest", "--home", str(other_home)]
    )
    assert rc == 1
    _assert_error_object(
        invalid, code="VALIDATION", command="test", plugin="test-bad-manifest"
    )
    assert not valid_marker.exists(), "manifest 非法时不得执行插件代码"


def test_status_hash_and_metadata_come_from_same_pinned_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """status 读取后磁盘立即被改写：同一份 pinned bytes 给出哈希与 metadata。"""
    home = tmp_path / "home"
    plugin_dir = _write_plugin(
        tmp_path / "status-race", name="status-race", version="0.1.0", tag="v1"
    )
    rc, _ = _run_json(
        capsys,
        ["--json", "enable", "status-race", "--path", str(plugin_dir), "--home", str(home)],
    )
    assert rc == 0
    pinned = _dir_sha256(plugin_dir)
    original_read = cli.read_pinned_raw

    def racing_read(path: str | Path) -> Any:
        pinned_raw = original_read(path)
        # 模拟哈希读取与 metadata 读取之间的改写窗口（v1 -> v2）。
        _write_plugin(
            plugin_dir, name="status-race", version="0.2.0", tag="v2"
        )
        return pinned_raw

    monkeypatch.setattr(cli, "read_pinned_raw", racing_read)
    rc, payload = _run_json(
        capsys, ["--json", "status", "status-race", "--home", str(home)]
    )
    assert rc == 0
    assert payload["sha256"] == pinned
    assert payload["actual_sha256"] == pinned
    assert payload["drift"] is False
    assert payload["info"]["version"] == "0.1.0"
    assert payload["info"]["dynamic_validated"] is False

    # 撤掉竞态注入后重读：新内容体现为 drift=true 且 metadata 为新版本。
    monkeypatch.setattr(cli, "read_pinned_raw", original_read)
    rc, drifted = _run_json(
        capsys, ["--json", "status", "status-race", "--home", str(home)]
    )
    assert rc == 0
    assert drifted["drift"] is True
    assert drifted["actual_sha256"] != pinned
    assert drifted["info"]["version"] == "0.2.0"


def test_watch_fingerprint_hash_and_metadata_share_one_pinned_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """watch 指纹：读取后立即改写磁盘，指纹里的 metadata 仍来自同一份 pinned bytes。"""
    home = tmp_path / "home"
    plugin_dir = _write_plugin(
        tmp_path / "watch-race", name="watch-race", version="0.1.0", tag="v1"
    )
    allow_path = _allowlist_file(home)
    allow_path.parent.mkdir(parents=True, exist_ok=True)
    pinned = _dir_sha256(plugin_dir)
    allow_path.write_text(
        json.dumps(
            {
                "version": 1,
                "enabled": {
                    "watch-race": {"path": str(plugin_dir.resolve()), "sha256": pinned}
                },
            }
        ),
        encoding="utf-8",
    )
    original_read = cli.read_pinned_raw

    def racing_read(path: str | Path) -> Any:
        pinned_raw = original_read(path)
        _write_plugin(
            plugin_dir, name="watch-race", version="0.2.0", tag="v2"
        )
        return pinned_raw

    monkeypatch.setattr(cli, "read_pinned_raw", racing_read)
    fingerprints = cli._disk_fingerprint(home)
    assert fingerprints["watch-race"][:3] == (
        "allowlist",
        str(plugin_dir.resolve()),
        pinned,
    )
    info_fp = fingerprints["watch-race"][3]
    assert isinstance(info_fp, tuple)
    assert info_fp[1] == "0.1.0", "metadata 必须来自同一份 pinned bytes，而非改写后的新内容"
