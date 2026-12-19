"""review_loop 的图与 CLI：内容草稿 → 评审 → 门禁 → 收尾。

这是 `docs/design/06-scaffold-guide.md` 的第二个完整下游：
只定义 state 键 / 业务节点 / 路由 / CLI，其余全部调用框架。
线程目录用自定义 `app_dir=".review-loop"`，演示框架的目录参数化。
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any

from loop_graph_core.cli import Parser, emit_json, runtime_error, thread_id_arg
from loop_graph_core.clock import SystemClock, seeded_rng
from loop_graph_core.gate import ENTRY_MODES, entry_node, gate_node, write_json
from loop_graph_core.graph import (
    END,
    GraphSpec,
    RecursionLimitError,
    StateValidationError,
    resolve_engine,
)
from loop_graph_core.graph.spec import GraphSpecError
from loop_graph_core.interaction import ConsoleInteraction
from loop_graph_core.runtime import Runtime
from loop_graph_core.session import (
    SessionError,
    inspect_thread,
    project,
    resume_thread,
    run_thread,
)
from loop_graph_core.store import (
    StoreError,
    new_thread_id,
    staged_artifacts,
    thread_dir,
)

#: 本应用在线程根下的目录名（演示 app_dir 参数化）。
APP_DIR = ".review-loop"
#: state 上限 / 枚举 / 合法键。
LIMITS: dict[str, int] = {"events": 50, "findings": 10}
ENUMS: dict[str, tuple[str, ...]] = {
    "status": ("running", "awaiting_approval", "done", "failed"),
    "entry_mode": ENTRY_MODES,
    "gate_decision": ("none", "approved", "rejected"),
    "verdict": ("pass", "revise"),
}
ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "thread_id",
        "entry_mode",
        "status",
        "phase",
        "events",
        "recover_phase",
        "gate_reason",
        "gate_decision",
        "gate_note",
        "revision_source",
        "topic",
        "draft",
        "verdict",
        "attempts",
        "max_attempts",
        "findings",
        "report",
    }
)
#: findings 只追加、保留最后 10 条。
REDUCERS = {"findings": lambda old, new: [*old, *new][-10:]}
#: recover 可回到的 phase。
RECOVERABLE_PHASES: tuple[str, ...] = ("draft", "review")
MAX_STEPS = 24


# --- 节点 --------------------------------------------------------------------


def entry(state: Mapping[str, Any], *, runtime: Runtime) -> dict[str, Any]:
    """框架 entry：四入口分流（run/approve/reject/recover）。"""
    return entry_node(state, runtime, recoverable_phases=RECOVERABLE_PHASES)


def draft(state: Mapping[str, Any], *, runtime: Runtime) -> dict[str, Any]:
    """产出一版草稿（确定性：版本号来自 attempts）。"""
    attempts = int(state.get("attempts", 0)) + 1
    text = f"{state.get('topic', '未命名')} · 草案 v{attempts}"
    directory = thread_dir(runtime.home, state["thread_id"], runtime.app_dir)
    with staged_artifacts(directory, "draft") as staging:
        write_json(staging / "draft.json", {"draft": text, "attempts": attempts})
    return {"draft": text, "attempts": attempts, "findings": [f"draft v{attempts}"]}


def review(state: Mapping[str, Any], *, runtime: Runtime) -> dict[str, Any]:
    """评审草稿：第二版起通过；超限则业务失败。"""
    attempts = int(state.get("attempts", 0))
    if attempts >= 2:
        return {"verdict": "pass", "findings": ["review: pass"]}
    if attempts >= int(state.get("max_attempts", 3)):
        return {"verdict": "revise", "status": "failed", "findings": ["review: 超限"]}
    return {"verdict": "revise", "findings": ["review: 需要修订"]}


def finalize(state: Mapping[str, Any], *, runtime: Runtime) -> dict[str, Any]:
    report = f"# 评审报告\n\n- 主题：{state.get('topic')}\n- 草稿：{state.get('draft')}\n- 尝试：{state.get('attempts')}\n"
    directory = thread_dir(runtime.home, state["thread_id"], runtime.app_dir)
    with staged_artifacts(directory, "finalize") as staging:
        (staging / "report.md").write_text(report, encoding="utf-8")
    return {"status": "done", "report": "report.md"}


# --- 路由 --------------------------------------------------------------------


def route_entry(state: Mapping[str, Any]) -> str:
    if state.get("status") == "failed":
        return END
    mode = state.get("entry_mode", "run")
    if mode in ("run", "reject"):
        return "draft"
    if mode == "approve":
        return "finalize" if state.get("status") == "awaiting_approval" else END
    if mode == "recover":
        target = state.get("recover_phase")
        return target if target in RECOVERABLE_PHASES else END
    return END


def route_review(state: Mapping[str, Any]) -> str:
    if state.get("status") == "failed":
        return END
    if state.get("verdict") == "pass":
        return "gate"
    return "draft"


# --- 图 ----------------------------------------------------------------------


def build_graph(runtime: Runtime) -> GraphSpec:
    return GraphSpec(
        entry="entry",
        nodes={
            "entry": partial(entry, runtime=runtime),
            "draft": partial(draft, runtime=runtime),
            "review": partial(review, runtime=runtime),
            "gate": partial(gate_node, runtime=runtime),
            "finalize": partial(finalize, runtime=runtime),
        },
        edges={"draft": "review", "gate": END, "finalize": END},
        conditional_edges={"entry": route_entry, "review": route_review},
    )


def _runtime(args: argparse.Namespace) -> Runtime:
    return Runtime(
        home=args.home,
        clock=SystemClock(),
        interaction=ConsoleInteraction(),
        app_dir=APP_DIR,
    )


def _options(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "engine": args.engine,
        "limits": LIMITS,
        "enums": ENUMS,
        "allowed_keys": ALLOWED_KEYS,
        "reducers": REDUCERS,
        "app_dir": APP_DIR,
    }


# --- CLI ---------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = Parser(prog="review_loop", description="内容评审循环（loop-graph-core 下游示例）")
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--engine", choices=("minigraph", "langgraph"), default=None)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="新建线程并跑到门禁")
    run.add_argument("--thread-id", type=thread_id_arg, default=None)
    run.add_argument("--topic", default="示例主题")
    run.add_argument("--seed", type=int, default=0)

    resume = sub.add_parser("resume", help="人审结论或 recover")
    resume.add_argument("thread_id", type=thread_id_arg)
    group = resume.add_mutually_exclusive_group(required=True)
    group.add_argument("--approve", action="store_true")
    group.add_argument("--reject", metavar="理由")
    group.add_argument("--recover", action="store_true")

    inspect = sub.add_parser("inspect", help="查看线程")
    inspect.add_argument("thread_id", type=thread_id_arg)
    inspect.add_argument("--history", action="store_true")

    sub.add_parser("engine", help="打印当前引擎")
    return parser


def _cmd_run(args: argparse.Namespace) -> int:
    runtime = _runtime(args)
    thread_id = args.thread_id or new_thread_id(runtime.clock, seeded_rng(args.seed), prefix="review")
    initial = {
        "thread_id": thread_id,
        "entry_mode": "run",
        "topic": args.topic,
        "attempts": 0,
        "max_attempts": 3,
        "findings": [],
    }
    final = run_thread(build_graph(runtime), initial, home=args.home, thread_id=thread_id,
                       clock=runtime.clock, max_steps=MAX_STEPS, **_options(args))
    emit_json(project(final, ("thread_id", "status", "phase", "attempts", "verdict", "findings")))
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    runtime = _runtime(args)
    decision = "approve" if args.approve else ("reject" if args.reject is not None else "recover")
    final = resume_thread(
        build_graph(runtime), args.thread_id, home=args.home, clock=runtime.clock,
        decision=decision, note=args.reject or "", max_steps=MAX_STEPS,
        recoverable_phases=RECOVERABLE_PHASES, **_options(args),
    )
    emit_json(project(final, ("thread_id", "status", "phase", "attempts", "verdict")))
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    emit_json(
        inspect_thread(
            args.home,
            args.thread_id,
            app_dir=APP_DIR,
            fields=("status", "thread_id", "phase", "attempts", "verdict"),
            history=args.history,
        )
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "run":
            return _cmd_run(args)
        if args.command == "resume":
            return _cmd_resume(args)
        if args.command == "inspect":
            return _cmd_inspect(args)
        emit_json({"engine": resolve_engine()})
        return 0
    except (StoreError, SessionError, GraphSpecError, StateValidationError, RecursionLimitError, RuntimeError, KeyError) as exc:
        return runtime_error(str(exc))


__all__ = ["APP_DIR", "build_graph", "build_parser", "main"]
