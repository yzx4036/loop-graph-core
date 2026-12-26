"""plugin 子命令：演示最小插件 + 热插拔 + 停用（全部在临时 home 内自包含）。

流程：写入单文件插件（节点类型 `demo_echo`，输出 `text + ":v1"`）→
`PluginManager(home).enable` → `compose_registry` → `build_graph` → `compile_graph`
→ `invoke` 得到 v1；改写插件为 v2，先验证 pinned 哈希门禁（`PluginIntegrityError`），
再用第二个 `PluginManager(home)` 只刷新磁盘 allowlist pinned 哈希（演示 manager 仍停在 v1，
新构图仍输出 v1），随后由演示 manager 自己调用 `reload()` 才切换到 v2 代际 —— 旧已编译图
仍输出 v1，新构图输出 v2；最后 `disable` —— 旧图仍可用，新构图 `resolve` 抛
`PluginDisabledError`（`DISABLED`）。
"""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path
from typing import Any

from loop_graph_core.cli import emit_json
from loop_graph_core.graph import DagSpec, build_graph, compile_graph
from loop_graph_core.plugins import (
    NodeRegistrySnapshot,
    PluginDisabledError,
    PluginIntegrityError,
    PluginManager,
)

from ..common import SubParsers

#: 演示用插件名、节点类型与输入文本。
PLUGIN_NAME = "demo-echo"
NODE_TYPE = "demo_echo"
ENTRY_TEXT = "hi"

#: 单文件插件模板：`tag` 决定输出后缀（v1 / v2）。
_PLUGIN_TEMPLATE = """from loop_graph_core.plugins import Plugin, plugin_node


@plugin_node({node_type!r})
def build_demo_echo(node):
    def run(state):
        return {{{node_type!r}: state.get("text", "") + ":{tag}"}}

    return run


PLUGIN = Plugin(name={name!r}, version={version!r}, api_version="1")
"""


def _write_plugin(directory: Path, *, tag: str, version: str) -> None:
    """写入单文件插件 `plugin.py`。"""
    directory.mkdir(parents=True, exist_ok=True)
    source = _PLUGIN_TEMPLATE.format(
        node_type=NODE_TYPE, tag=tag, name=PLUGIN_NAME, version=version
    )
    (directory / "plugin.py").write_text(source, encoding="utf-8")


def _demo_dag() -> DagSpec:
    """只含一个插件节点类型的最小 DAG 规格。"""
    return DagSpec.from_dict(
        {
            "schema_version": 1,
            "entry": "n1",
            "nodes": [{"id": "n1", "type": NODE_TYPE}],
        }
    )


def _invoke_with_registry(manager: PluginManager) -> tuple[NodeRegistrySnapshot, str]:
    """快照构图 → 编译 → invoke，返回快照与节点输出。"""
    snapshot = manager.compose_registry()
    graph = build_graph(_demo_dag(), snapshot)
    compiled = compile_graph(graph, max_steps=10, engine="minigraph")
    state = compiled.invoke({"text": ENTRY_TEXT})
    return snapshot, str(state.get(NODE_TYPE, ""))


def _cmd_demo(args: argparse.Namespace) -> int:
    """跑完整插件生命周期演示：v1 → 漂移拒绝 → refresh/reload v2 → disable。"""
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if args.home is not None:
        home = Path(args.home)
    else:
        temp_dir = tempfile.TemporaryDirectory(prefix="full-demo-plugin-")
        home = Path(temp_dir.name)
    plugin_dir = home / "demo-echo-plugin"
    try:
        manager = PluginManager(home)
        _write_plugin(plugin_dir, tag="v1", version="0.1.0")
        manager.enable(PLUGIN_NAME, plugin_dir)

        # v1：构图并保留旧已编译图（old_graph），后续热插拔不得影响它。
        snapshot_v1 = manager.compose_registry()
        old_graph = compile_graph(
            build_graph(_demo_dag(), snapshot_v1), max_steps=10, engine="minigraph"
        )
        v1_output = str(old_graph.invoke({"text": ENTRY_TEXT}).get(NODE_TYPE, ""))
        if v1_output != f"{ENTRY_TEXT}:v1":
            raise RuntimeError(f"插件 v1 输出异常：{v1_output!r}")

        # 改写为 v2：allowlist pinned 哈希不一致，未 refresh 的 reload 必须被拒绝。
        _write_plugin(plugin_dir, tag="v2", version="0.2.0")
        integrity_code: str | None = None
        try:
            manager.reload(PLUGIN_NAME)
        except PluginIntegrityError as exc:
            integrity_code = exc.code
        if integrity_code != "INTEGRITY":
            raise RuntimeError(f"v2 改写后 reload 应被 pinned 哈希门禁拒绝，实际：{integrity_code!r}")

        # 用一个只写磁盘控制面的第二个 manager 刷新 allowlist pinned 哈希（等同 CLI
        # `reload --refresh`）；演示 manager 的活动代际仍是 v1，不会被这次刷新切走。
        disk = PluginManager(home)
        disk.enable(PLUGIN_NAME, plugin_dir, refresh=True)
        before_reload_output = _invoke_with_registry(manager)[1]
        if before_reload_output != f"{ENTRY_TEXT}:v1":
            raise RuntimeError(
                f"磁盘 refresh 后、reload 前新构图应仍输出 v1，实际：{before_reload_output!r}"
            )

        # 只有演示 manager 自己调用 reload() 才切换到 v2 代际。
        reload_status = manager.reload(PLUGIN_NAME)
        old_after_reload = str(old_graph.invoke({"text": ENTRY_TEXT}).get(NODE_TYPE, ""))
        after_reload_output = _invoke_with_registry(manager)[1]
        if old_after_reload != f"{ENTRY_TEXT}:v1" or after_reload_output != f"{ENTRY_TEXT}:v2":
            raise RuntimeError(
                f"热插拔读数异常：旧图={old_after_reload!r}，新图={after_reload_output!r}"
            )

        # 停用：旧图继续可用；新构图 resolve 抛 PluginDisabledError（DISABLED）。
        disabled_status = manager.disable(PLUGIN_NAME)
        old_after_disable = str(old_graph.invoke({"text": ENTRY_TEXT}).get(NODE_TYPE, ""))
        if old_after_disable != f"{ENTRY_TEXT}:v1":
            raise RuntimeError(f"停用后旧图应保留 v1 输出，实际：{old_after_disable!r}")
        disabled_error: dict[str, Any]
        try:
            manager.compose_registry().resolve(NODE_TYPE)
        except PluginDisabledError as exc:
            disabled_error = {
                "error_type": type(exc).__name__,
                "code": exc.code,
                "message": str(exc),
            }
        else:
            raise RuntimeError("停用后新构图 resolve 应抛出 PluginDisabledError")
        if disabled_error["code"] != "DISABLED":
            raise RuntimeError(f"停用错误码异常：{disabled_error}")

        emit_json(
            {
                "status": "ok",
                "home": str(home),
                "plugin": PLUGIN_NAME,
                "node_type": NODE_TYPE,
                "v1_output": v1_output,
                "before_reload_output": before_reload_output,
                "after_reload_output": after_reload_output,
                "v2_state_version": reload_status.state_version,
                "old_graph_preserved": {
                    "after_reload": old_after_reload,
                    "after_disable": old_after_disable,
                },
                "reload": {
                    "integrity_gate": {
                        "error_type": "PluginIntegrityError",
                        "code": integrity_code,
                    },
                    "state": reload_status.state,
                },
                "disabled": {
                    "status": disabled_status.state,
                    "new_compose_error_type": disabled_error["error_type"],
                    "new_compose_error_code": disabled_error["code"],
                },
            }
        )
        return 0
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


def register(subparsers: SubParsers) -> None:
    """注册插件热插拔演示。"""
    group = subparsers.add_parser("plugin", help="插件系统：最小插件 + 热插拔 + 停用")
    sub = group.add_subparsers(dest="plugin_command", required=True)
    demo = sub.add_parser("demo", help="最小插件 v1 → 热插拔 v2 → 停用（临时 home 自包含）")
    demo.set_defaults(func=_cmd_demo)
