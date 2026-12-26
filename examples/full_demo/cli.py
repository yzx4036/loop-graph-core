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

from .commands import (
    agent,
    artifacts,
    context,
    dag,
    debug,
    demo,
    graph,
    llm,
    monitor,
    patch,
    plugin,
    ppt,
    provider,
    review,
    session,
    store,
    subscription,
    tenant,
)
from .common import add_global_options

#: 子命令模块注册表（顺序即 `--help` 里的顺序）。
COMMANDS = (
    graph,
    session,
    dag,
    review,
    provider,
    subscription,
    store,
    agent,
    debug,
    context,
    monitor,
    llm,
    patch,
    artifacts,
    tenant,
    plugin,
    ppt,
    demo,
)

def build_parser() -> Parser:
    """构造 full_demo 的 argparse 命令树。"""
    parser = Parser(prog="full_demo", description="loop-graph-core 全功能 demo")
    add_global_options(parser)
    sub = parser.add_subparsers(dest="command", required=True)
    for module in COMMANDS:
        module.register(sub)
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
