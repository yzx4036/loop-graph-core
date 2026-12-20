"""full_demo 的公共件：全局参数、Runtime 构造、线程目录与 JSON 输出。

每个子命令模块只关心自己的参数和业务节点；`--home` / `--engine`、
统一的 app_dir（`.full-demo`）与结果投影都在这里收口。
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from loop_graph_core.cli import emit_json, runtime_error, thread_id_arg
from loop_graph_core.clock import SystemClock
from loop_graph_core.interaction import ConsoleInteraction
from loop_graph_core.runtime import Runtime
from loop_graph_core.session import project
from loop_graph_core.store import load_state, thread_dir

#: 本应用在线程根下的目录名：所有子命令共用（设计 12-full-demo 的约定）。
APP_DIR = ".full-demo"


class SubParsers(Protocol):
    """argparse 子命令注册表的最小公开形状（不依赖私有的 _SubParsersAction）。"""

    def add_parser(self, name: str, **kwargs: Any) -> argparse.ArgumentParser:
        ...


def add_global_options(parser: argparse.ArgumentParser) -> None:
    """全局参数：`--home`（需要线程目录的子命令必填）与 `--engine`。"""
    parser.add_argument("--home", type=Path, default=None, help="线程根目录（需要线程目录的子命令必填）")
    parser.add_argument(
        "--engine",
        choices=("minigraph", "langgraph"),
        default=None,
        help="执行引擎（缺省自动：装了 LangGraph 用它）",
    )


def add_thread_arg(
    parser: argparse.ArgumentParser, *, positional: bool = True, required: bool = False
) -> None:
    """线程 id 参数：positional 给 resume/inspect，`--thread-id` 给 run。"""
    if positional:
        parser.add_argument("thread_id", type=thread_id_arg)
    else:
        parser.add_argument("--thread-id", type=thread_id_arg, default=None, required=required)


def add_seed(parser: argparse.ArgumentParser) -> None:
    """`--seed`：RNG 由 seed 决定，同 seed 同结果。"""
    parser.add_argument("--seed", type=int, default=0)


def runtime(args: argparse.Namespace) -> Runtime:
    """按命令行构造 Runtime：系统时钟、控制台交互、统一 app_dir。"""
    return Runtime(home=args.home, clock=SystemClock(), interaction=ConsoleInteraction(), app_dir=APP_DIR)


def thread_directory(home: Path, thread_id: str) -> Path:
    """统一 app_dir 下的线程目录。"""
    return thread_dir(home, thread_id, APP_DIR)


def thread_seed(home: Path, thread_id: str) -> int:
    """只读一眼线程的 seed（RNG 确定性用）；真正的状态读写在 session 的锁内完成。"""
    return int(load_state(thread_directory(home, thread_id)).get("seed", 0))


def emit_state(state: Mapping[str, Any], fields: Sequence[str]) -> None:
    """按字段表投影 state 后输出单个 JSON（CLI result 契约）。"""
    emit_json(project(state, tuple(fields)))


def not_implemented(args: argparse.Namespace) -> int:
    """占位命令：明确说明尚未实现，返回退出码 1（CLI 契约仍只有 0/1）。

    占位解析器统一 `set_defaults(func=not_implemented, placeholder=True,
    placeholder_label="<组> <子命令>")`；`placeholder` 供元测试把它们排除出能力清单。
    """
    label = getattr(args, "placeholder_label", args.command)
    return runtime_error(f"{label}：尚未实现（后续迭代交付）")
