"""graph 子命令：引擎解析（`run` / `parity` 是迭代 12 的占位）。

旧两个 demo 各自的 `engine` 命令合并为唯一的 `graph engine`：显式 `--engine`
优先，未指定时按 `LOOP_ENGINE` / 可用性自动选择。
"""

from __future__ import annotations

import argparse

from loop_graph_core.cli import emit_json
from loop_graph_core.graph import resolve_engine
from loop_graph_core.graph.engine import ENGINE_ENV

from ..common import SubParsers, not_implemented


def _cmd_engine(args: argparse.Namespace) -> int:
    """打印当前引擎：显式选择优先，否则自动解析（装了 LangGraph 即 langgraph）。"""
    selected = resolve_engine({ENGINE_ENV: args.engine}) if args.engine else resolve_engine()
    emit_json({"engine": selected})
    return 0


def register(subparsers: SubParsers) -> None:
    group = subparsers.add_parser("graph", help="图能力：引擎解析（run/parity 见迭代 12）")
    sub = group.add_subparsers(dest="graph_command", required=True)

    engine = sub.add_parser("engine", help="打印当前引擎")
    engine.set_defaults(func=_cmd_engine)

    for name, help_text in (("run", "运行图规格"), ("parity", "双引擎一致性对比")):
        parser = sub.add_parser(name, help=f"{help_text}（迭代 12 未实现）")
        parser.set_defaults(func=not_implemented, placeholder=True, placeholder_label=f"graph {name}")
