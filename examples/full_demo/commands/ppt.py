"""ppt 命令：用插件定制任务编排实现 PPT 制作（最小可运行示例）。

流程：写入单文件插件（ppt_outline / ppt_slides / ppt_export 三个节点），
通过 PluginManager 加载并用 DAG 编排 `outline -> slides -> export`，输出结构化
JSON 与 Markdown 幻灯片产物；再改写插件热插拔切换主题策略（v1 -> v2），
验证旧已编译图仍产出 v1、新构图产出 v2。
"""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path
from typing import Any

from loop_graph_core.cli import emit_json
from loop_graph_core.graph import DagSpec, build_graph, compile_graph
from loop_graph_core.plugins import NodeRegistrySnapshot, PluginManager

from ..common import SubParsers

#: 示例插件名与节点类型。
PLUGIN_NAME = "ppt-builder"
OUTLINE_NODE = "ppt_outline"
SLIDES_NODE = "ppt_slides"
EXPORT_NODE = "ppt_export"
#: demo 默认主题与输出文件名。
DEFAULT_THEME = "blue"
OUTPUT_NAME = "slides.md"

#: 单文件插件模板：{theme_strategy} 控制 v1/v2 主题策略。
_PLUGIN_TEMPLATE = r'''from __future__ import annotations

from pathlib import Path

from loop_graph_core.plugins import Plugin, plugin_node


def _theme_label(theme: str) -> str:
    {theme_strategy}


@plugin_node({outline_node!r})
def build_outline(node):
    def run(state):
        topic = str(state.get("topic", "Untitled"))
        outline = [
            {{"title": f"{{topic}}: Overview", "bullets": ["Goal", "Audience", "Outcome"]}},
            {{"title": f"{{topic}}: Problem", "bullets": ["Pain point", "Why now"]}},
            {{"title": f"{{topic}}: Solution", "bullets": ["Core idea", "Demo flow"]}},
            {{"title": f"{{topic}}: Next Steps", "bullets": ["Action", "Owner", "Timeline"]}},
        ]
        return {{"outline": outline}}

    return run


@plugin_node({slides_node!r})
def build_slides(node):
    def run(state):
        outline = list(state.get("outline", []))
        slides = []
        for index, item in enumerate(outline, start=1):
            slides.append(
                {{
                    "index": index,
                    "title": str(item.get("title", f"Slide {{index}}")),
                    "bullets": [str(b) for b in item.get("bullets", [])],
                }}
            )
        return {{"slides": slides}}

    return run


@plugin_node({export_node!r})
def build_export(node):
    params = node.params or {{}}
    theme = str(params.get("theme", "blue"))
    output_name = str(params.get("output_name", "slides.md"))

    def run(state):
        slides = list(state.get("slides", []))
        theme_label = _theme_label(theme)
        lines = [f"<!-- theme: {{theme_label}} -->", ""]
        for idx, slide in enumerate(slides):
            lines.append(f"# {{slide['title']}}")
            lines.append("")
            for bullet in slide.get("bullets", []):
                lines.append(f"- {{bullet}}")
            lines.append("")
            lines.append(f"> Theme: {{theme_label}} | Slide {{slide['index']}}/{{len(slides)}}")
            if idx != len(slides) - 1:
                lines.append("")
                lines.append("---")
                lines.append("")
        out_dir = Path(str(state.get("output_dir", ".")))
        out_dir.mkdir(parents=True, exist_ok=True)
        artifact_path = out_dir / output_name
        artifact_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        return {{
            "artifact_path": str(artifact_path),
            "slide_count": len(slides),
            "theme": theme_label,
        }}

    return run


PLUGIN = Plugin(name={name!r}, version={version!r}, api_version="1")
'''


def _write_plugin(directory: Path, *, version: str, theme_strategy: str) -> None:
    """写入单文件 PPT 插件。"""
    directory.mkdir(parents=True, exist_ok=True)
    source = _PLUGIN_TEMPLATE.format(
        name=PLUGIN_NAME,
        version=version,
        outline_node=OUTLINE_NODE,
        slides_node=SLIDES_NODE,
        export_node=EXPORT_NODE,
        theme_strategy=theme_strategy,
    )
    (directory / "plugin.py").write_text(source, encoding="utf-8")


def _ppt_dag(*, theme: str, output_name: str) -> DagSpec:
    """最小 PPT 编排 DAG：outline -> slides -> export（export 为末端节点）。"""
    return DagSpec.from_dict(
        {
            "schema_version": 1,
            "entry": "outline",
            "nodes": [
                {"id": "outline", "type": OUTLINE_NODE},
                {"id": "slides", "type": SLIDES_NODE},
                {
                    "id": "export",
                    "type": EXPORT_NODE,
                    "params": {"theme": theme, "output_name": output_name},
                },
            ],
            "edges": [
                ["outline", "slides"],
                ["slides", "export"],
            ],
        }
    )


def _invoke(manager: PluginManager, *, topic: str, output_dir: Path, theme: str, output_name: str) -> dict[str, Any]:
    """按当前注册表构图并执行一次 PPT 编排。"""
    snapshot: NodeRegistrySnapshot = manager.compose_registry()
    graph = build_graph(_ppt_dag(theme=theme, output_name=output_name), snapshot)
    compiled = compile_graph(graph, max_steps=20, engine="minigraph")
    state = compiled.invoke({"topic": topic, "output_dir": str(output_dir)})
    return {
        "topic": topic,
        "artifact_path": str(state.get("artifact_path", "")),
        "slide_count": int(state.get("slide_count", 0)),
        "theme": str(state.get("theme", "")),
        "slides": list(state.get("slides", [])),
    }


def _cmd_demo(args: argparse.Namespace) -> int:
    """PPT 插件编排示例：v1 导出 -> 改写插件 -> refresh + reload -> v2 导出。"""
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if args.home is not None:
        home = Path(args.home)
    else:
        temp_dir = tempfile.TemporaryDirectory(prefix="full-demo-ppt-")
        home = Path(temp_dir.name)
    plugin_dir = home / "ppt-plugin"
    out_base = Path(args.out) if args.out else home
    out_v1 = out_base / "out-v1"
    out_v2 = out_base / "out-v2"
    topic = "LoopGraph Plugin PPT"
    try:
        manager = PluginManager(home)
        _write_plugin(
            plugin_dir,
            version="0.1.0",
            theme_strategy='return f"{theme}-v1"',
        )
        manager.enable(PLUGIN_NAME, plugin_dir)

        # v1：构图并保留已编译图，后续热插拔不得影响它。
        snapshot_v1 = manager.compose_registry()
        old_graph = compile_graph(
            build_graph(_ppt_dag(theme=DEFAULT_THEME, output_name=OUTPUT_NAME), snapshot_v1),
            max_steps=20,
            engine="minigraph",
        )
        v1_state = old_graph.invoke({"topic": topic, "output_dir": str(out_v1)})
        v1 = {
            "artifact_path": str(v1_state.get("artifact_path", "")),
            "slide_count": int(v1_state.get("slide_count", 0)),
            "theme": str(v1_state.get("theme", "")),
        }
        v1_path = Path(v1["artifact_path"])
        if not v1_path.is_file() or v1["slide_count"] <= 0:
            raise RuntimeError(f"v1 产物异常：{v1}")
        if v1["theme"] != f"{DEFAULT_THEME}-v1":
            raise RuntimeError(f"v1 主题异常：{v1['theme']!r}")

        # v2：改写插件策略（blue -> sunset），先用第二个 manager refresh allowlist pinned hash，
        # 再由原 manager reload() 切换活动代际。
        _write_plugin(
            plugin_dir,
            version="0.2.0",
            theme_strategy='return "sunset-v2" if theme == "blue" else f"{theme}-v2"',
        )
        disk = PluginManager(home)
        disk.enable(PLUGIN_NAME, plugin_dir, refresh=True)
        reload_status = manager.reload(PLUGIN_NAME)

        old_after_reload = old_graph.invoke({"topic": topic, "output_dir": str(out_v1 / "after-reload")})
        v2 = _invoke(manager, topic=topic, output_dir=out_v2, theme=DEFAULT_THEME, output_name=OUTPUT_NAME)
        v2_path = Path(v2["artifact_path"])

        old_graph_preserved = str(old_after_reload.get("theme", "")) == v1["theme"]
        hotplug_ok = (
            v2_path.is_file()
            and v2["slide_count"] > 0
            and v2["theme"] != v1["theme"]
            and old_graph_preserved
            and reload_status.state == "enabled"
        )
        if not hotplug_ok:
            raise RuntimeError(
                f"热插拔断言失败：v1={v1!r} v2={v2!r} old_after_reload={old_after_reload!r}"
            )

        emit_json(
            {
                "status": "ok",
                "home": str(home),
                "plugin": PLUGIN_NAME,
                "topic": topic,
                "v1": v1,
                "v2": {
                    "artifact_path": v2["artifact_path"],
                    "slide_count": v2["slide_count"],
                    "theme": v2["theme"],
                },
                "old_graph_preserved": old_graph_preserved,
                "hotplug_ok": hotplug_ok,
                "reload_state": reload_status.state,
            }
        )
        return 0
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


def register(subparsers: SubParsers) -> None:
    """注册 PPT 插件编排示例。"""
    group = subparsers.add_parser("ppt", help="插件定制任务编排：PPT 制作示例")
    sub = group.add_subparsers(dest="ppt_command", required=True)
    demo = sub.add_parser("demo", help="PPT 插件编排（v1 导出 -> 热插拔 v2，临时 home 可卸载）")
    demo.add_argument("--out", default=None, help="输出目录（缺省使用临时 home 下的 out-v1/out-v2）")
    demo.set_defaults(func=_cmd_demo)
