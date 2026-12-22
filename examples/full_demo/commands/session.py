"""session 子命令：`entry → work → gate` 的迭代图（可恢复、可人审）。

迁移自旧的最小 demo：命令名由 `run/resume/inspect` 变为
`session run/resume/inspect`，线程统一落在 `.full-demo`。

图：`entry`（四入口分流）→ `work`（注入 RNG/clock）→ `gate`（人审落盘）→ END；
`approve` 走 `finalize` → done；`reject` 回 `work` 且 `gate_rejections+1`；
`recover` 回到失败 phase（demo 里 entry 会清除 `fail_next`，演示一次成功的 recover）。

同时演示框架能力：

- 引擎可切换：`--engine minigraph|langgraph`（缺省自动；装了 LangGraph 用它）；
- reducer：`notes` 是追加型键（保留最后 10 条），`events` 由引擎维护；
- 会话编排：run / resume / recover 都走 `loop_graph_core.session`；
- 失败快照：`run --fail` 制造一次运行错误，`failure.json` 落盘后可 recover。
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from functools import partial
from typing import Any

from loop_graph_core.cli import emit_json, runtime_error
from loop_graph_core.clock import SystemClock, seeded_rng
from loop_graph_core.gate import ENTRY_MODES, entry_node, gate_node, write_json
from loop_graph_core.graph import END, GraphSpec
from loop_graph_core.interaction import NonInteractiveInteraction
from loop_graph_core.runtime import Runtime
from loop_graph_core.session import inspect_thread, project, resume_thread, run_thread
from loop_graph_core.store import load_history, load_state, new_thread_id, staged_artifacts

from ..common import (
    APP_DIR,
    SubParsers,
    add_seed,
    add_thread_arg,
    emit_state,
    runtime,
    thread_directory,
    thread_seed,
)

#: state 上限（events 环形保留条数；notes 由 reducer 保留最后 10 条）。
LIMITS: dict[str, int] = {"events": 50, "notes": 10}
#: state 枚举（demo 自己的业务契约）。
ENUMS: dict[str, tuple[str, ...]] = {
    "status": ("running", "awaiting_approval", "done", "failed", "escalated"),
    "entry_mode": ENTRY_MODES,
    "revision_source": ("review", "gate"),
    "gate_decision": ("none", "approved", "rejected"),
}
#: 合法 state 键（未知键直接失败）。
ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "thread_id",
        "entry_mode",
        "status",
        "phase",
        "events",
        "failure",
        "seed",
        "gate_rejections",
        "max_gate_rejections",
        "gate_reason",
        "gate_decision",
        "gate_note",
        "revision_source",
        "recover_phase",
        "work_value",
        "work_runs",
        "notes",
        "fail_next",
    }
)
#: 归并规则：notes 只追加、保留最后 10 条（events 由引擎维护，不在 reducers 里）。
REDUCERS = {"notes": lambda old, new: [*old, *new][-10:]}
#: recover 可回到的 phase 白名单（demo 的全部业务节点）。
RECOVERABLE_PHASES: tuple[str, ...] = ("work", "gate")
#: 步数预算：图很小，32 足够覆盖 reject 回边与 recover。
MAX_STEPS = 32
#: CLI 回显的字段。
RESULT_FIELDS = ("thread_id", "status", "phase", "work_runs", "gate_rejections", "notes")
#: inspect 投影字段。
INSPECT_FIELDS = ("status", "thread_id", "phase", "work_runs", "gate_rejections")


# --- 节点 --------------------------------------------------------------------


def entry(state: Mapping[str, Any], *, runtime: Runtime) -> dict[str, Any]:
    """框架 entry 节点 + demo 自己的驳回计数与 recover 清理。"""
    update = entry_node(state, runtime, recoverable_phases=RECOVERABLE_PHASES)
    mode = state.get("entry_mode", "run")
    if mode == "reject" and update.get("status") == "awaiting_approval":
        update["gate_rejections"] = int(state.get("gate_rejections", 0)) + 1
    if mode == "recover" and update.get("status") == "running":
        # 人已经把失败原因修掉：清掉故障开关，让恢复真的能跑完。
        update["fail_next"] = False
    return update


def work(state: Mapping[str, Any], *, runtime: Runtime, rng: Any) -> dict[str, Any]:
    """模拟一轮工作：RNG 出一个值、clock 记时间，产物经事务提交。"""
    if state.get("fail_next"):
        raise RuntimeError("demo: work 节点故障（用 resume --recover 演示恢复）")
    directory = thread_directory(runtime.home, state["thread_id"])
    value = round(rng.random(), 6)
    runs = int(state.get("work_runs", 0)) + 1
    with staged_artifacts(directory, "work") as staging:
        write_json(
            staging / "work.json",
            {"value": value, "runs": runs, "at": runtime.clock.now().isoformat()},
        )
    return {"work_value": value, "work_runs": runs, "notes": [f"work#{runs}={value}"]}


def finalize(state: Mapping[str, Any], *, runtime: Runtime) -> dict[str, Any]:
    """人审通过后的收尾：落 `final.json`，置 done。"""
    directory = thread_directory(runtime.home, state["thread_id"])
    with staged_artifacts(directory, "finalize") as staging:
        write_json(
            staging / "final.json",
            {"status": "done", "approved": True, "at": runtime.clock.now().isoformat()},
        )
    return {"status": "done", "notes": ["finalize: approved"]}


# --- 路由 --------------------------------------------------------------------


def route_entry(state: Mapping[str, Any]) -> str:
    """entry 四入口分流：run → work；approve → finalize；reject → work；recover → phase。"""
    if state.get("status") == "failed":
        return END
    mode = state.get("entry_mode", "run")
    if mode == "run":
        return "work"
    if mode == "approve":
        return "finalize" if state.get("status") == "awaiting_approval" else END
    if mode == "reject":
        return "work" if state.get("status") == "awaiting_approval" else END
    if mode == "recover":
        if state.get("status") != "running":
            return END
        # 引擎在 entry 执行前把 phase 覆盖成 "entry"：目标由会话层注入 recover_phase。
        phase = state.get("recover_phase")
        return phase if phase in RECOVERABLE_PHASES else END
    return END


# --- 图 ----------------------------------------------------------------------


def build_graph(runtime: Runtime, rng: Any) -> GraphSpec:
    """组装 demo 图：entry 条件边，work/gate/finalize 静态边。"""
    return GraphSpec(
        entry="entry",
        nodes={
            "entry": partial(entry, runtime=runtime),
            "work": partial(work, runtime=runtime, rng=rng),
            "gate": partial(gate_node, runtime=runtime),
            "finalize": partial(finalize, runtime=runtime),
        },
        edges={"work": "gate", "gate": END, "finalize": END},
        conditional_edges={"entry": route_entry},
    )


def _graph(args: argparse.Namespace, seed: int) -> GraphSpec:
    """按命令行构造图（RNG 由 seed 决定，保证同 seed 同结果）。"""
    return build_graph(runtime(args), seeded_rng(seed))


def _compile_options(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "engine": args.engine,
        "limits": LIMITS,
        "enums": ENUMS,
        "allowed_keys": ALLOWED_KEYS,
        "reducers": REDUCERS,
        "snapshot_meta": lambda state: {"status": state.get("status")},
    }


# --- 子命令 ------------------------------------------------------------------


def _cmd_run(args: argparse.Namespace) -> int:
    rt = runtime(args)
    thread_id = args.thread_id or new_thread_id(rt.clock, seeded_rng(args.seed))
    initial: dict[str, Any] = {
        "thread_id": thread_id,
        "entry_mode": "run",
        "seed": args.seed,
        # 显式记录演示用恢复目标：若 work 失败，recover 允许回到此 phase。
        "recover_phase": "work",
        "gate_rejections": 0,
        "max_gate_rejections": 3,
        "notes": [],
        "fail_next": bool(args.fail),
    }
    final = run_thread(
        _graph(args, args.seed),
        initial,
        home=rt.home,
        thread_id=thread_id,
        clock=rt.clock,
        max_steps=MAX_STEPS,
        app_dir=APP_DIR,
        **_compile_options(args),
    )
    emit_state(final, RESULT_FIELDS)
    return 0


def _resume_decision(args: argparse.Namespace) -> tuple[str, str]:
    if args.approve:
        return "approve", ""
    if args.reject is not None:
        return "reject", args.reject
    return "recover", ""


def _cmd_resume(args: argparse.Namespace) -> int:
    rt = runtime(args)
    decision, note = _resume_decision(args)
    final = resume_thread(
        _graph(args, thread_seed(rt.home, args.thread_id)),
        args.thread_id,
        home=rt.home,
        clock=rt.clock,
        decision=decision,
        note=note,
        max_steps=MAX_STEPS,
        app_dir=APP_DIR,
        recoverable_phases=RECOVERABLE_PHASES,
        **_compile_options(args),
    )
    emit_state(final, RESULT_FIELDS)
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    if args.history:
        emit_json(load_history(thread_directory(args.home, args.thread_id)))
    else:
        emit_json(
            inspect_thread(
                args.home,
                args.thread_id,
                app_dir=APP_DIR,
                fields=INSPECT_FIELDS,
            )
        )
    return 0


def _cmd_gate(args: argparse.Namespace) -> int:
    """查看实际 gate.json，并投影待审内容、recover 目标与 reject 计数。"""
    directory = thread_directory(args.home, args.thread_id)
    try:
        state = load_state(directory)
        gate_path = directory / "gate.json"
        gate = json.loads(gate_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return runtime_error(f"无法读取有效 gate.json（{directory / 'gate.json'}）：{exc}")
    if not isinstance(gate, dict):
        return runtime_error(f"gate.json 必须是 JSON 对象：{directory / 'gate.json'}")
    emit_json(
        {
            "thread_id": args.thread_id,
            "gate": gate,
            "pending_content": {
                "phase": state.get("phase"),
                "work_value": state.get("work_value"),
                "notes": state.get("notes", []),
            },
            "recover_phase": state.get("recover_phase"),
            "reject_count": int(state.get("gate_rejections", 0)),
        }
    )
    return 0


def _cmd_project(args: argparse.Namespace) -> int:
    """按字段列表调用框架 `project()`，展示稳定的 CLI 结果投影。"""
    state = load_state(thread_directory(args.home, args.thread_id))
    emit_json(project(state, tuple(args.fields)))
    return 0


def _cmd_auto_approve(args: argparse.Namespace) -> int:
    """不读取 stdin 的自动审批：用 NonInteractiveInteraction + `auto_approve=True`。"""
    rt = Runtime(
        home=args.home,
        clock=SystemClock(),
        interaction=NonInteractiveInteraction(),
        app_dir=APP_DIR,
    )
    thread_id = args.thread_id or new_thread_id(rt.clock, seeded_rng(args.seed), prefix="auto")
    initial: dict[str, Any] = {
        "thread_id": thread_id,
        "entry_mode": "run",
        "seed": args.seed,
        "recover_phase": "work",
        "gate_rejections": 0,
        "max_gate_rejections": 3,
        "notes": [],
        "fail_next": False,
    }
    final = run_thread(
        build_graph(rt, seeded_rng(args.seed)),
        initial,
        home=rt.home,
        thread_id=thread_id,
        clock=rt.clock,
        max_steps=MAX_STEPS,
        auto_approve=True,
        app_dir=APP_DIR,
        **_compile_options(args),
    )
    emit_json(
        {
            "thread_id": thread_id,
            "status": final.get("status"),
            "gate_decision": final.get("gate_decision"),
            "events": final.get("events", []),
            "auto_approved": final.get("status") == "done" and final.get("gate_decision") == "approved",
        }
    )
    return 0


def register(subparsers: SubParsers) -> None:
    """`session {run,resume,inspect,gate,project,auto-approve}`：会话与门禁演示。"""
    group = subparsers.add_parser("session", help="会话编排：run / resume / inspect / gate / project / auto-approve")
    sub = group.add_subparsers(dest="session_command", required=True)

    run_p = sub.add_parser("run", help="新建线程并跑到 gate")
    add_thread_arg(run_p, positional=False)
    add_seed(run_p)
    run_p.add_argument("--fail", action="store_true", help="让 work 节点失败（演示 recover）")
    run_p.set_defaults(func=_cmd_run, needs_home=True)

    resume_p = sub.add_parser("resume", help="从 entry 恢复（人审结论或 recover）")
    add_thread_arg(resume_p)
    decision = resume_p.add_mutually_exclusive_group(required=True)
    decision.add_argument("--approve", action="store_true")
    decision.add_argument("--reject", metavar="理由")
    decision.add_argument("--recover", action="store_true")
    resume_p.set_defaults(func=_cmd_resume, needs_home=True)

    inspect_p = sub.add_parser("inspect", help="查看线程 state / 快照历史")
    add_thread_arg(inspect_p)
    inspect_p.add_argument("--history", action="store_true")
    inspect_p.set_defaults(func=_cmd_inspect, needs_home=True)

    gate_p = sub.add_parser("gate", help="查看 gate payload / 待审内容 / recover 目标 / reject 计数")
    add_thread_arg(gate_p)
    gate_p.set_defaults(func=_cmd_gate, needs_home=True)

    project_p = sub.add_parser("project", help="按指定字段投影线程 state")
    add_thread_arg(project_p)
    project_p.add_argument(
        "--fields",
        nargs="+",
        default=["status", "thread_id", "phase", "work_runs", "gate_rejections"],
        help="结果字段（缺失键显式输出 null）",
    )
    project_p.set_defaults(func=_cmd_project, needs_home=True)

    auto_p = sub.add_parser("auto-approve", help="非交互自动审批（不读取 stdin）")
    add_thread_arg(auto_p, positional=False)
    add_seed(auto_p)
    auto_p.set_defaults(func=_cmd_auto_approve, needs_home=True)
