"""review 子命令：内容草稿 → 评审 → 门禁 → 收尾（迁移自旧的内容评审 demo）。

这是 `docs/design/06-scaffold-guide.md` 的完整下游：只定义 state 键 /
业务节点 / 路由 / CLI，其余全部调用框架。旧实现用自定义 `app_dir=".review-loop"`
演示目录参数化；合并进 full_demo 后按设计 12-full-demo 的约定统一为 `.full-demo`。
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
from functools import partial
from typing import Any

from loop_graph_core.cli import emit_json
from loop_graph_core.clock import seeded_rng
from loop_graph_core.gate import ENTRY_MODES, entry_node, gate_node, write_json
from loop_graph_core.graph import END, GraphSpec
from loop_graph_core.runtime import Runtime
from loop_graph_core.session import inspect_thread, resume_thread, run_thread
from loop_graph_core.store import new_thread_id, staged_artifacts

from ..common import (
    APP_DIR,
    SubParsers,
    add_seed,
    add_thread_arg,
    emit_state,
    runtime,
    thread_directory,
)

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
        "failure",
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
#: run / resume / inspect 各自回显的字段。
RUN_FIELDS = ("thread_id", "status", "phase", "attempts", "verdict", "findings")
RESUME_FIELDS = ("thread_id", "status", "phase", "attempts", "verdict")
INSPECT_FIELDS = ("status", "thread_id", "phase", "attempts", "verdict")


# --- 节点 --------------------------------------------------------------------


def entry(state: Mapping[str, Any], *, runtime: Runtime) -> dict[str, Any]:
    """框架 entry：四入口分流（run/approve/reject/recover）。"""
    return entry_node(state, runtime, recoverable_phases=RECOVERABLE_PHASES)


def draft(state: Mapping[str, Any], *, runtime: Runtime) -> dict[str, Any]:
    """产出一版草稿（确定性：版本号来自 attempts）。"""
    attempts = int(state.get("attempts", 0)) + 1
    text = f"{state.get('topic', '未命名')} · 草案 v{attempts}"
    directory = thread_directory(runtime.home, state["thread_id"])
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
    directory = thread_directory(runtime.home, state["thread_id"])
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


def _options(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "engine": args.engine,
        "limits": LIMITS,
        "enums": ENUMS,
        "allowed_keys": ALLOWED_KEYS,
        "reducers": REDUCERS,
        "app_dir": APP_DIR,
    }


# --- 子命令 ------------------------------------------------------------------


def _cmd_run(args: argparse.Namespace) -> int:
    rt = runtime(args)
    thread_id = args.thread_id or new_thread_id(rt.clock, seeded_rng(args.seed), prefix="review")
    initial = {
        "thread_id": thread_id,
        "entry_mode": "run",
        "topic": args.topic,
        "attempts": 0,
        "max_attempts": 3,
        "findings": [],
    }
    final = run_thread(
        build_graph(rt),
        initial,
        home=rt.home,
        thread_id=thread_id,
        clock=rt.clock,
        max_steps=MAX_STEPS,
        **_options(args),
    )
    emit_state(final, RUN_FIELDS)
    return 0


def _cmd_resume(args: argparse.Namespace) -> int:
    rt = runtime(args)
    decision = "approve" if args.approve else ("reject" if args.reject is not None else "recover")
    final = resume_thread(
        build_graph(rt),
        args.thread_id,
        home=rt.home,
        clock=rt.clock,
        decision=decision,
        note=args.reject or "",
        max_steps=MAX_STEPS,
        recoverable_phases=RECOVERABLE_PHASES,
        **_options(args),
    )
    emit_state(final, RESUME_FIELDS)
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    emit_json(
        inspect_thread(
            args.home,
            args.thread_id,
            app_dir=APP_DIR,
            fields=INSPECT_FIELDS,
            history=args.history,
        )
    )
    return 0


def register(subparsers: SubParsers) -> None:
    """`review {run,resume,inspect}`：内容评审循环。"""
    group = subparsers.add_parser("review", help="内容评审循环：run / resume / inspect")
    sub = group.add_subparsers(dest="review_command", required=True)

    run_p = sub.add_parser("run", help="新建线程并跑到门禁")
    add_thread_arg(run_p, positional=False)
    run_p.add_argument("--topic", default="示例主题")
    add_seed(run_p)
    run_p.set_defaults(func=_cmd_run, needs_home=True)

    resume_p = sub.add_parser("resume", help="人审结论或 recover")
    add_thread_arg(resume_p)
    decision = resume_p.add_mutually_exclusive_group(required=True)
    decision.add_argument("--approve", action="store_true")
    decision.add_argument("--reject", metavar="理由")
    decision.add_argument("--recover", action="store_true")
    resume_p.set_defaults(func=_cmd_resume, needs_home=True)

    inspect_p = sub.add_parser("inspect", help="查看线程")
    add_thread_arg(inspect_p)
    inspect_p.add_argument("--history", action="store_true")
    inspect_p.set_defaults(func=_cmd_inspect, needs_home=True)
