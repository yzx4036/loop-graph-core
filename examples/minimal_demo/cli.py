"""minimal_demo 的图与 CLI。

图：`entry`（四入口分流）→ `work`（注入 RNG/clock）→ `gate`（人审落盘）→ END；
`approve` 走 `finalize` → done；`reject` 回 `work` 且 `gate_rejections+1`；
`recover` 回到失败 phase（demo 里 entry 会清除 `fail_next`，演示一次成功的 recover）。

同时演示框架的四个能力：

- 引擎可切换：`--engine minigraph|langgraph`（缺省自动；装了 LangGraph 用它）；
- reducer：`notes` 是追加型键（保留最后 10 条），`events` 由引擎维护；
- 会话编排：run / resume / recover 都走 `loop_graph_core.session`；
- 失败快照：`run --fail` 制造一次运行错误，`failure.json` 落盘后可 recover；
- per-task DAG：`dag validate` / `dag run` 把 JSON DAG 规格编译成同一套 `GraphSpec`。
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any

from loop_graph_core.cli import emit_json, runtime_error, thread_id_arg
from loop_graph_core.clock import SystemClock, seeded_rng
from loop_graph_core.gate import ENTRY_MODES, entry_node, gate_node, write_json
from loop_graph_core.graph import (
    END,
    GraphSpec,
    RecursionLimitError,
    StateValidationError,
    resolve_engine,
)
from loop_graph_core.graph import build_graph as build_dag_graph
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
    DEFAULT_APP_DIR,
    StoreError,
    load_history,
    load_state,
    new_thread_id,
    staged_artifacts,
    thread_dir,
)

from .dag_demo import (
    DAG_REDUCERS,
    DAG_RESULT_FIELDS,
    demo_predicates,
    demo_registry,
    load_dag,
)

#: state 上限（events 环形保留条数）。
LIMITS: dict[str, int] = {"events": 50}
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
    directory = thread_dir(runtime.home, state["thread_id"])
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
    directory = thread_dir(runtime.home, state["thread_id"])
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


def _demo_runtime(args: argparse.Namespace) -> Runtime:
    return Runtime(home=args.home, clock=SystemClock(), interaction=ConsoleInteraction())


def _graph(args: argparse.Namespace, seed: int) -> GraphSpec:
    """按命令行构造图（RNG 由 seed 决定，保证同 seed 同结果）。"""
    return build_graph(_demo_runtime(args), seeded_rng(seed))


def _compile_options(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "engine": args.engine,
        "limits": LIMITS,
        "enums": ENUMS,
        "allowed_keys": ALLOWED_KEYS,
        "reducers": REDUCERS,
        "snapshot_meta": lambda state: {"status": state.get("status")},
    }


# --- CLI ---------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """`minimal_demo [--home DIR] [--engine E] {run,resume,inspect,dag,engine} ...`。

    `--home` 不再是全局必填（`dag validate` 不需要线程目录）；需要线程目录的
    命令在 `main` 里显式检查，并也给 `dag run` 留了子命令级的 `--home`。
    """
    parser = argparse.ArgumentParser(prog="minimal_demo", description="loop_graph_core 最小 demo")
    parser.add_argument("--home", type=Path, default=None, help="线程根目录（run/resume/inspect/dag run 必填）")
    parser.add_argument(
        "--engine",
        choices=("minigraph", "langgraph"),
        default=None,
        help="执行引擎（缺省自动：装了 LangGraph 用它）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="新建线程并跑到 gate")
    run_p.add_argument("--thread-id", type=thread_id_arg, default=None)
    run_p.add_argument("--seed", type=int, default=0)
    run_p.add_argument("--fail", action="store_true", help="让 work 节点失败（演示 recover）")

    resume_p = sub.add_parser("resume", help="从 entry 恢复（人审结论或 recover）")
    resume_p.add_argument("thread_id", type=thread_id_arg)
    group = resume_p.add_mutually_exclusive_group(required=True)
    group.add_argument("--approve", action="store_true")
    group.add_argument("--reject", metavar="理由")
    group.add_argument("--recover", action="store_true")

    inspect_p = sub.add_parser("inspect", help="查看线程 state / 快照历史")
    inspect_p.add_argument("thread_id", type=thread_id_arg)
    inspect_p.add_argument("--history", action="store_true")

    dag_p = sub.add_parser("dag", help="per-task DAG：校验或运行 JSON 规格")
    dag_sub = dag_p.add_subparsers(dest="dag_command", required=True)

    dag_validate = dag_sub.add_parser("validate", help="校验 DAG JSON 规格（含 demo registry 类型检查）")
    dag_validate.add_argument("--spec", type=Path, required=True, help="DAG JSON 文件")

    dag_run = dag_sub.add_parser("run", help="运行 DAG（线程落盘，可 inspect）")
    dag_run.add_argument("--spec", type=Path, required=True, help="DAG JSON 文件")
    dag_run.add_argument("--thread-id", type=thread_id_arg, required=True)
    # 子命令级 --home：支持 `dag run ... --home DIR`（缺省沿用全局 --home）。
    dag_run.add_argument("--home", type=Path, default=argparse.SUPPRESS, help="线程根目录（也可放在 dag 之前）")

    sub.add_parser("engine", help="打印当前引擎")
    return parser


def _cmd_run(args: argparse.Namespace) -> int:
    runtime = _demo_runtime(args)
    thread_id = args.thread_id or new_thread_id(runtime.clock, seeded_rng(args.seed))
    initial: dict[str, Any] = {
        "thread_id": thread_id,
        "entry_mode": "run",
        "seed": args.seed,
        "gate_rejections": 0,
        "max_gate_rejections": 3,
        "notes": [],
        "fail_next": bool(args.fail),
    }
    final = run_thread(
        _graph(args, args.seed),
        initial,
        home=runtime.home,
        thread_id=thread_id,
        clock=runtime.clock,
        max_steps=MAX_STEPS,
        **_compile_options(args),
    )
    emit_json(project(final, RESULT_FIELDS))
    return 0


def _resume_decision(args: argparse.Namespace) -> tuple[str, str]:
    if args.approve:
        return "approve", ""
    if args.reject is not None:
        return "reject", args.reject
    return "recover", ""


def _cmd_resume(args: argparse.Namespace) -> int:
    runtime = _demo_runtime(args)
    decision, note = _resume_decision(args)
    # 只读一眼 seed（RNG 确定性用）；真正的状态读写在 session 的锁内完成。
    directory = thread_dir(runtime.home, args.thread_id, DEFAULT_APP_DIR)
    seed = int(load_state(directory).get("seed", 0))
    final = resume_thread(
        _graph(args, seed),
        args.thread_id,
        home=runtime.home,
        clock=runtime.clock,
        decision=decision,
        note=note,
        max_steps=MAX_STEPS,
        recoverable_phases=RECOVERABLE_PHASES,
        **_compile_options(args),
    )
    emit_json(project(final, RESULT_FIELDS))
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    if args.history:
        emit_json(load_history(thread_dir(args.home, args.thread_id, DEFAULT_APP_DIR)))
    else:
        emit_json(
            inspect_thread(
                args.home,
                args.thread_id,
                fields=("status", "thread_id", "phase", "work_runs", "gate_rejections"),
            )
        )
    return 0


def _cmd_dag_validate(args: argparse.Namespace) -> int:
    """解析 + 校验 + 用 demo registry / predicates 试构图（未知类型或判定名也在这里暴露）。"""
    dag = load_dag(args.spec)
    build_dag_graph(dag, demo_registry(), predicates=demo_predicates())
    emit_json(
        {
            "valid": True,
            "entry": dag.entry,
            "nodes": [node.id for node in dag.nodes.values()],
            "edges": len(dag.edges),
            "transitions": len(dag.transitions),
        }
    )
    return 0


def _cmd_dag_run(args: argparse.Namespace) -> int:
    """把 DAG 编译成 GraphSpec 后走会话层执行：线程目录落盘，可 inspect。"""
    dag = load_dag(args.spec)
    spec = build_dag_graph(dag, demo_registry(), predicates=demo_predicates())
    runtime = _demo_runtime(args)
    initial: dict[str, Any] = {
        "thread_id": args.thread_id,
        "dag": dag.to_dict(),
        "items": [],
        "notes": [],
    }
    final = run_thread(
        spec,
        initial,
        home=runtime.home,
        thread_id=args.thread_id,
        clock=runtime.clock,
        max_steps=MAX_STEPS,
        engine=args.engine,
        reducers=DAG_REDUCERS,
    )
    emit_json(project(final, DAG_RESULT_FIELDS))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口：运行错误折算退出码 1（stdout 保持为空）。"""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "dag":
            if args.dag_command == "validate":
                return _cmd_dag_validate(args)
            if args.home is None:
                parser.error("dag run 需要 --home")
            return _cmd_dag_run(args)
        if args.home is None:
            parser.error(f"{args.command} 需要 --home")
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


# 供测试直接调用的编译入口（与 CLI 使用同一套选项）。
__all__ = [
    "ALLOWED_KEYS",
    "ENUMS",
    "LIMITS",
    "REDUCERS",
    "build_graph",
    "build_parser",
    "main",
]
