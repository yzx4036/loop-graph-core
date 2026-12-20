"""full_demo 的唯一入口：argparse + 子命令注册表。

新增能力 = `commands/` 下新模块提供 `register(subparsers)`，再在 `COMMANDS`
里加一行；CLI 本身不含业务逻辑。

全局参数（`--home` / `--engine`）在组之前；`--home` 只在需要线程目录的
子命令上强制（`dag validate` 不需要），由各模块用 `needs_home=True` 声明。
"""

from __future__ import annotations

from collections.abc import Sequence

from loop_graph_core.cli import Parser, runtime_error
from loop_graph_core.graph import RecursionLimitError, StateValidationError
from loop_graph_core.graph.spec import GraphSpecError
from loop_graph_core.session import SessionError
from loop_graph_core.store import StoreError

from .commands import dag, demo, graph, provider, review, session
from .common import SubParsers, add_global_options, not_implemented

#: 子命令模块注册表（顺序即 `--help` 里的顺序）。
COMMANDS = (graph, session, dag, review, provider, demo)

#: 设计 12 里尚未实现的命令入口：(组名, 迭代, 说明, 子命令)。
#: 只进 `--help` 与占位解析器，不计入已实现能力；对应迭代落地时删除并建真实模块。
PLANNED_COMMANDS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("store", "迭代 12", "线程存储与快照", ()),
    ("agent", "迭代 13", "工具循环", ()),
    ("debug", "迭代 14", "调试协议", ("dap", "cdp")),
    ("context", "迭代 15", "上下文检索", ()),
    ("monitor", "迭代 15", "采样监控", ()),
    ("llm", "迭代 15", "LLM 接入", ()),
    ("patch", "迭代 15", "补丁落地", ()),
    ("artifacts", "迭代 15", "产物清单", ()),
)


def _register_planned(subparsers: SubParsers) -> None:
    """注册计划中的命令入口：`--help` 可见、执行时退出码 1。"""
    for group, iteration, help_text, children in PLANNED_COMMANDS:
        parser = subparsers.add_parser(group, help=f"{help_text}（{iteration} 未实现）")
        parser.set_defaults(
            func=not_implemented, placeholder=True, placeholder_label=group
        )
        if not children:
            continue
        child_sub = parser.add_subparsers(dest=f"{group}_command", required=True)
        for child in children:
            child_parser = child_sub.add_parser(child, help=f"（{iteration} 未实现）")
            child_parser.set_defaults(
                func=not_implemented, placeholder=True, placeholder_label=f"{group} {child}"
            )


def build_parser() -> Parser:
    """`full_demo [--home DIR] [--engine E] {graph,session,dag,review,provider,demo} ...`。"""
    parser = Parser(prog="full_demo", description="loop-graph-core 全功能 demo")
    add_global_options(parser)
    sub = parser.add_subparsers(dest="command", required=True)
    for module in COMMANDS:
        module.register(sub)
    _register_planned(sub)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口：运行错误折算退出码 1（stdout 保持为空）。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "needs_home", False) and args.home is None:
        parser.error(f"{args.command} 需要 --home")
    try:
        return int(args.func(args))
    except (
        StoreError,
        SessionError,
        GraphSpecError,
        StateValidationError,
        RecursionLimitError,
        RuntimeError,
        KeyError,
    ) as exc:
        return runtime_error(str(exc))
