"""graph 子命令：最小图执行、输入校验、失败快照与双引擎 parity。

`run` / `parity` 均通过框架 session 层执行，并复用 session demo 的业务图、
state 合约与 reducer。`run` 支持造非法初始 state，展示未知键、枚举和上限
校验；`--fail` 故意让 work 节点抛错，并以 JSON 诊断说明落盘的失败状态。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from loop_graph_core.cli import emit_json, runtime_error
from loop_graph_core.clock import SystemClock, seeded_rng
from loop_graph_core.graph import HAS_LANGGRAPH, resolve_engine
from loop_graph_core.graph.engine import ENGINE_ENV
from loop_graph_core.interaction import ConsoleInteraction
from loop_graph_core.runtime import Runtime
from loop_graph_core.session import run_thread
from loop_graph_core.store import StoreError, load_failure, load_state, new_thread_id

from ..common import APP_DIR, SubParsers, add_seed, add_thread_arg, thread_directory
from . import session


def _cmd_engine(args: argparse.Namespace) -> int:
    """打印当前引擎：显式选择优先，否则自动解析（装了 LangGraph 即 langgraph）。"""
    selected = resolve_engine({ENGINE_ENV: args.engine}) if args.engine else resolve_engine()
    emit_json({"engine": selected})
    return 0


def _initial(thread_id: str, seed: int, *, fail: bool, invalid: str | None) -> dict[str, Any]:
    """组装最小 flow 初始 state；`invalid` 只用于明确展示框架校验错误。"""
    initial: dict[str, Any] = {
        "thread_id": thread_id,
        "entry_mode": "run",
        "seed": seed,
        "gate_rejections": 0,
        "max_gate_rejections": 3,
        "notes": ["seed: start"],
        "fail_next": fail,
    }
    if invalid == "unknown-key":
        initial["unexpected"] = "reject me"
    elif invalid == "enum":
        initial["status"] = "not-a-valid-status"
    elif invalid == "limit":
        # events 是引擎记账键（入口不校验），这里用有上限的业务键演示 limits。
        initial["notes"] = [f"note-{index}" for index in range(session.LIMITS["notes"] + 1)]
    return initial


def _run_one(args: argparse.Namespace, *, home: Path, thread_id: str, engine: str | None) -> dict[str, Any]:
    """跑一轮最小图并返回最终 state（使用 session 同款 reducer / validation）。"""
    rt = Runtime(
        home=home,
        clock=SystemClock(),
        interaction=ConsoleInteraction(),
        app_dir=APP_DIR,
    )
    return run_thread(
        session.build_graph(rt, seeded_rng(args.seed)),
        _initial(
            thread_id,
            args.seed,
            fail=getattr(args, "fail", False),
            invalid=getattr(args, "invalid", None),
        ),
        home=home,
        thread_id=thread_id,
        clock=rt.clock,
        max_steps=session.MAX_STEPS,
        engine=engine,
        limits=session.LIMITS,
        enums=session.ENUMS,
        allowed_keys=session.ALLOWED_KEYS,
        reducers=session.REDUCERS,
        app_dir=APP_DIR,
        snapshot_meta=lambda state: {"status": state.get("status")},
    )


def _cmd_run(args: argparse.Namespace) -> int:
    """跑 entry → work → gate；可展示校验错误或失败快照。"""
    home = args.home
    thread_id = args.thread_id or new_thread_id(SystemClock(), seeded_rng(args.seed), prefix="graph")
    directory = thread_directory(home, thread_id)
    try:
        final = _run_one(args, home=home, thread_id=thread_id, engine=args.engine)
    except Exception as exc:  # noqa: BLE001 - 展示框架失败检查点，不让异常破坏 CLI 契约
        failure = load_failure(directory)
        state: dict[str, Any] | None = None
        if (directory / "state.json").is_file():
            try:
                state = load_state(directory)
            except (OSError, StoreError):
                state = None
        if (
            args.fail
            and "demo: work 节点故障" in str(exc)
            and failure is not None
            and failure.get("error") == "node_error"
            and failure.get("phase") == "work"
            and state is not None
            and state.get("status") == "failed"
        ):
            return runtime_error(
                json.dumps(
                    {
                        "error": str(exc),
                        "failure": {
                            "phase": failure.get("phase"),
                            "recoverable": failure.get("recoverable"),
                            "error": failure.get("error"),
                        },
                        "state": {
                            "status": state.get("status"),
                            "phase": state.get("phase"),
                            "work_runs": state.get("work_runs"),
                        },
                    },
                    ensure_ascii=False,
                )
            )
        return runtime_error(str(exc))
    emit_json(
        {
            "thread_id": thread_id,
            "status": final.get("status"),
            "phase": final.get("phase"),
            "work_runs": final.get("work_runs"),
            "gate_rejections": final.get("gate_rejections"),
            "notes": final.get("notes", []),
            "events": final.get("events", []),
            "reducer": "notes append-only (last 10)",
        }
    )
    return 0


def _cmd_parity(args: argparse.Namespace) -> int:
    """同 seed 对比 minigraph / langgraph 的终态与 events。"""
    engines = ["minigraph"]
    if HAS_LANGGRAPH:
        engines.append("langgraph")
    readings: dict[str, dict[str, Any]] = {}
    for engine in engines:
        engine_home = args.home / f"parity-{engine}"
        thread_id = f"{args.thread_id or 'graph-parity'}-{engine}"
        final = _run_one(args, home=engine_home, thread_id=thread_id, engine=engine)
        readings[engine] = {
            "status": final.get("status"),
            "phase": final.get("phase"),
            "work_value": final.get("work_value"),
            "events": final.get("events", []),
        }
    if not HAS_LANGGRAPH:
        emit_json(
            {
                "status": "skipped",
                "reason": "未安装 langgraph：仅运行 minigraph，无法进行双引擎 parity 比较",
                "seed": args.seed,
                "minigraph": readings["minigraph"],
            }
        )
        return 0
    left, right = readings["minigraph"], readings["langgraph"]
    equal = left == right
    emit_json(
        {
            "status": "ok" if equal else "failed",
            "seed": args.seed,
            "equal": equal,
            "minigraph": left,
            "langgraph": right,
        }
    )
    return 0 if equal else 1


def register(subparsers: SubParsers) -> None:
    """`graph {engine,run,parity}`：执行、校验与双引擎对比。"""
    group = subparsers.add_parser("graph", help="图能力：引擎、run 与双引擎 parity")
    sub = group.add_subparsers(dest="graph_command", required=True)

    engine = sub.add_parser("engine", help="打印当前引擎")
    engine.set_defaults(func=_cmd_engine)

    run_p = sub.add_parser("run", help="运行 entry → work → gate 最小图")
    add_thread_arg(run_p, positional=False)
    add_seed(run_p)
    modes = run_p.add_mutually_exclusive_group()
    modes.add_argument("--fail", action="store_true", help="让 work 失败并展示 failure.json / state")
    modes.add_argument(
        "--invalid",
        choices=("unknown-key", "enum", "limit"),
        help="注入非法 state，演示未知键 / 枚举 / events 上限校验",
    )
    run_p.set_defaults(func=_cmd_run, needs_home=True)

    parity = sub.add_parser("parity", help="同 seed 对比 minigraph / langgraph")
    add_seed(parity)
    add_thread_arg(parity, positional=False)
    parity.set_defaults(func=_cmd_parity, needs_home=True)
