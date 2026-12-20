"""demo 子命令：总剧本，串起全部已实现子命令。

在一个线程根下按依赖顺序依次跑：

- `graph engine`；
- `store snapshot` / `history` / `diff` / `rollback` / `lock` / `size`；
- `session run` → `resume --approve` → `inspect`；
- `session gate` / `project`；独立的 `resume --reject` 与 `auto-approve`；
- `session run --fail` → `resume --recover`（预期失败路径，严格校验失败现场）；
- `dag validate` / `dag run`（三个示例规格）→ `dag inspect`；
- `review run` → `resume --approve` → `inspect`；
- `provider list` / `status` / `require`（含未登录错误路径的预期捕获）。

每一步都在进程内走真实 CLI（`main(argv)`），捕获它的 stdout/stderr，并把显式
`--engine` 透传给所有执行步骤；最终只输出一个 JSON 摘要：每步
`{step, status, key readings}`，任一非预期失败即 `ok=false` + `failed_step` 并退出码 1。

`--home` 可省略：每次调用新建独立临时目录（连续调用互不干扰）；显式给定时沿用
持久化与线程冲突保护（同一个 home 重跑会在线程冲突处失败，且不覆盖原线程）。
全程离线、固定 seed、不依赖 langgraph。
"""

from __future__ import annotations

import argparse
import io
import json
import tempfile
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loop_graph_core.cli import emit_json
from loop_graph_core.store import load_failure, load_state

from ..common import SubParsers, thread_directory
from .dag import DAGS_DIR, EXAMPLE_SPECS, PREDICATE_SPEC

#: 总剧本覆盖的全部 DAG 示例规格。
SPECS: tuple[str, ...] = (*EXAMPLE_SPECS, PREDICATE_SPEC)
#: 固定 seed：RNG 驱动的读数可复现。
SEED = 42
#: 总剧本各线程的 id（互不冲突，也便于事后 inspect）。
SESSION_THREAD = "demo-session"
FAIL_THREAD = "demo-session-fail"
REVIEW_THREAD = "demo-review"
GRAPH_THREAD = "demo-graph"
GRAPH_FAIL_THREAD = "demo-graph-fail"
STORE_THREAD = "demo-store-thread"
REJECT_THREAD = "demo-session-reject"
AUTO_THREAD = "demo-session-auto"
#: 每个 DAG 规格对应的线程 id。
DAG_THREADS: dict[str, str] = {
    "happy_path.json": "demo-dag-happy",
    "fix_path.json": "demo-dag-fix",
    "predicate_path.json": "demo-dag-predicate",
}


@dataclass(frozen=True)
class _Context:
    """总剧本上下文：线程根 + 显式引擎（None = 自动选择）。"""

    home: Path
    engine: str | None = None

    def argv(self, *args: str) -> list[str]:
        """拼一次 CLI 调用：显式 `--engine` 与 `--home` 作为全局参数放最前。"""
        prefix: list[str] = ["--engine", self.engine] if self.engine else []
        return [*prefix, "--home", str(self.home), *args]


#: 单步动作：拿到上下文，返回关键读数（必须含 status）。
StepFn = Callable[[_Context], dict[str, Any]]


@dataclass(frozen=True)
class Step:
    """总剧本的一步：展示名 + 对应的 CLI 叶子路径 + 动作。

    `command` 与 `steps()` 一起供元测试和 argparse 真实命令树、测试覆盖清单三方核对。
    """

    name: str
    command: tuple[str, ...]
    action: StepFn


@dataclass(frozen=True)
class _Result:
    """一次进程内 CLI 调用的产物：退出码 + stdout 原文 + 解析结果 + stderr 文本。"""

    code: int
    stdout: str
    payload: Any
    stderr: str


def _invoke(argv: Sequence[str]) -> _Result:
    """进程内跑一次真实 CLI，捕获 stdout/stderr（摘要输出不被子命令污染）。"""
    from ..cli import main  # 延迟导入：cli 在顶层注册本模块，避免循环导入

    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(argv))
    stdout = out.getvalue().strip()
    return _Result(
        code=code,
        stdout=stdout,
        payload=json.loads(stdout) if stdout else None,
        stderr=err.getvalue().strip(),
    )


def _ok(result: _Result) -> Any:
    """断言退出码 0 并返回 JSON；否则抛错（由总剧本记成失败步骤）。"""
    if result.code != 0:
        raise RuntimeError(f"退出码 {result.code}：{result.stderr or '无 stderr'}")
    if result.payload is None:
        raise RuntimeError("退出码 0 但 stdout 不是 JSON")
    return result.payload


def _expect_error(result: _Result, *, hint: str) -> dict[str, Any]:
    """严格校验预期失败：退出码 1、stdout 为空、诊断含明确形态。

    任何一条不满足都抛错 → 总剧本立即终止并标出该步骤：同名线程冲突、
    其它偶发错误绝不会被当成「预期故障」继续往下 recover。
    """
    if result.code != 1:
        raise RuntimeError(f"预期退出码 1，实际 {result.code}")
    if result.stdout:
        raise RuntimeError(f"预期失败路径的 stdout 为空，实际：{result.stdout[:200]!r}")
    if hint not in result.stderr:
        raise RuntimeError(f"错误诊断不符合预期形态（缺少 {hint!r}）：{result.stderr}")
    return {"status": "expected-error", "exit_code": 1, "error": result.stderr}


# --- 单步动作 ----------------------------------------------------------------


def _step_engine(context: _Context) -> dict[str, Any]:
    payload = _ok(_invoke(context.argv("graph", "engine")))
    return {"status": "ok", "engine": payload["engine"]}


def _step_graph_run(context: _Context) -> dict[str, Any]:
    payload = _ok(
        _invoke(
            context.argv("graph", "run", "--thread-id", GRAPH_THREAD, "--seed", str(SEED))
        )
    )
    if payload["status"] != "awaiting_approval" or "seed: start" not in payload["notes"]:
        raise RuntimeError(f"graph run 终态 / append-only notes 不符合预期：{payload}")
    return {
        "status": "ok",
        "state": payload["status"],
        "events": payload["events"],
        "notes": payload["notes"],
        "reducer": payload["reducer"],
    }


def _step_graph_fail(context: _Context) -> dict[str, Any]:
    result = _invoke(
        context.argv("graph", "run", "--thread-id", GRAPH_FAIL_THREAD, "--seed", str(SEED), "--fail")
    )
    readings = _expect_error(result, hint='"error"')
    try:
        payload = json.loads(result.stderr)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"graph run --fail 未输出结构化失败快照诊断：{result.stderr}") from exc
    if (
        "demo: work 节点故障" not in payload.get("error", "")
        or
        payload.get("failure", {}).get("phase") != "work"
        or payload.get("state", {}).get("status") != "failed"
    ):
        raise RuntimeError(f"graph run --fail 快照读数异常：{payload}")
    return {
        **readings,
        "state": payload["state"]["status"],
        "failure_phase": payload["failure"]["phase"],
        "recoverable": payload["failure"]["recoverable"],
    }


def _step_graph_parity(context: _Context) -> dict[str, Any]:
    payload = _ok(_invoke(context.argv("graph", "parity", "--seed", str(SEED))))
    if payload["status"] == "skipped":
        return {"status": "skipped", "reason": payload["reason"], "seed": payload["seed"]}
    if payload.get("equal") is not True:
        raise RuntimeError(f"graph parity 不一致：{payload}")
    return {
        "status": "ok",
        "equal": payload["equal"],
        "seed": payload["seed"],
        "events": payload["minigraph"]["events"],
        "terminal_status": payload["minigraph"]["status"],
    }


def _step_store_seed(context: _Context) -> dict[str, Any]:
    payload = _ok(
        _invoke(context.argv("session", "run", "--thread-id", STORE_THREAD, "--seed", str(SEED)))
    )
    return {"status": "ok", "thread_id": payload["thread_id"], "state": payload["status"]}


def _step_store_snapshot(context: _Context) -> dict[str, Any]:
    payload = _ok(_invoke(context.argv("store", "snapshot", STORE_THREAD)))
    return {"status": "ok", "thread_id": payload["thread_id"], "snapshot": payload["snapshot"]}


def _step_store_mutate(context: _Context) -> dict[str, Any]:
    payload = _ok(
        _invoke(context.argv("session", "resume", STORE_THREAD, "--reject", "store demo mutation"))
    )
    return {"status": "ok", "state": payload["status"], "work_runs": payload["work_runs"]}


def _step_store_diff(context: _Context) -> dict[str, Any]:
    payload = _ok(_invoke(context.argv("store", "diff", STORE_THREAD, "2", "4")))
    if not payload["changes"]:
        raise RuntimeError("store diff 未报告第 2、4 轮快照之间的 state 变化")
    return {
        "status": "ok",
        "from": payload["from"],
        "to": payload["to"],
        "changed_keys": sorted(payload["changes"]),
    }


def _step_store_rollback(context: _Context) -> dict[str, Any]:
    payload = _ok(_invoke(context.argv("store", "rollback", STORE_THREAD, "2")))
    if payload["verified"] is not True or payload["state"].get("work_runs") != 1:
        raise RuntimeError(f"store rollback 回读不符合旧快照：{payload}")
    return {
        "status": "ok",
        "snapshot": payload["snapshot"],
        "verified": payload["verified"],
        "work_runs": payload["state"]["work_runs"],
    }


def _step_store_history(context: _Context) -> dict[str, Any]:
    payload = _ok(_invoke(context.argv("store", "history", STORE_THREAD)))
    return {
        "status": "ok",
        "count": payload["count"],
        "snapshot_numbers": [item["n"] for item in payload["snapshots"]],
    }


def _step_store_lock(context: _Context) -> dict[str, Any]:
    payload = _ok(_invoke(context.argv("store", "lock", STORE_THREAD)))
    return {
        "status": "ok",
        "processes": payload["processes"],
        "writers": sorted(payload["writers"]),
        "no_lost_updates": payload["no_lost_updates"],
    }


def _step_store_size(context: _Context) -> dict[str, Any]:
    payload = _ok(_invoke(context.argv("store", "size", "demo-store-oversized")))
    if payload["error_type"] != "StateTooLargeError" or payload["state_written"] is not False:
        raise RuntimeError(f"store size guard 未按预期拒绝：{payload}")
    return {
        "status": "expected-error",
        "error_type": payload["error_type"],
        "limit_bytes": payload["limit_bytes"],
        "state_written": payload["state_written"],
    }


def _step_session_run(context: _Context) -> dict[str, Any]:
    payload = _ok(
        _invoke(context.argv("session", "run", "--thread-id", SESSION_THREAD, "--seed", str(SEED)))
    )
    return {"status": "ok", "thread_id": payload["thread_id"], "state": payload["status"]}


def _step_session_approve(context: _Context) -> dict[str, Any]:
    payload = _ok(_invoke(context.argv("session", "resume", SESSION_THREAD, "--approve")))
    return {"status": "ok", "state": payload["status"]}


def _step_session_gate(context: _Context) -> dict[str, Any]:
    payload = _ok(_invoke(context.argv("session", "gate", SESSION_THREAD)))
    if payload["gate"]["decision"] != "none" or payload["reject_count"] != 0:
        raise RuntimeError(f"初始 gate payload 不符合预期：{payload}")
    return {
        "status": "ok",
        "decision": payload["gate"]["decision"],
        "pending_phase": payload["pending_content"]["phase"],
        "recover_phase": payload["recover_phase"],
        "reject_count": payload["reject_count"],
    }


def _step_session_project(context: _Context) -> dict[str, Any]:
    payload = _ok(
        _invoke(
            context.argv(
                "session",
                "project",
                SESSION_THREAD,
                "--fields",
                "thread_id",
                "status",
                "phase",
                "work_runs",
            )
        )
    )
    if set(payload) != {"thread_id", "status", "phase", "work_runs"}:
        raise RuntimeError(f"session project 字段集合不符：{payload}")
    return {"status": "ok", "projected": payload}


def _step_session_reject_seed(context: _Context) -> dict[str, Any]:
    payload = _ok(
        _invoke(context.argv("session", "run", "--thread-id", REJECT_THREAD, "--seed", str(SEED)))
    )
    return {"status": "ok", "thread_id": payload["thread_id"], "state": payload["status"]}


def _step_session_reject(context: _Context) -> dict[str, Any]:
    payload = _ok(
        _invoke(context.argv("session", "resume", REJECT_THREAD, "--reject", "demo reject"))
    )
    if payload["gate_rejections"] != 1 or payload["work_runs"] != 2:
        raise RuntimeError(f"reject 未计数或未重新执行 work：{payload}")
    return {
        "status": "ok",
        "state": payload["status"],
        "gate_rejections": payload["gate_rejections"],
        "work_runs": payload["work_runs"],
    }


def _step_session_auto_approve(context: _Context) -> dict[str, Any]:
    payload = _ok(
        _invoke(context.argv("session", "auto-approve", "--thread-id", AUTO_THREAD, "--seed", str(SEED)))
    )
    if payload["auto_approved"] is not True:
        raise RuntimeError(f"session auto-approve 未完成自动审批：{payload}")
    return {
        "status": "ok",
        "state": payload["status"],
        "gate_decision": payload["gate_decision"],
        "events": payload["events"],
        "auto_approved": payload["auto_approved"],
    }


def _step_session_inspect(context: _Context) -> dict[str, Any]:
    # `session inspect --history` 直接输出快照索引（列表），不是线程摘要。
    payload = _ok(_invoke(context.argv("session", "inspect", SESSION_THREAD, "--history")))
    return {"status": "ok", "iterations": len(payload)}


def _step_session_fail(context: _Context) -> dict[str, Any]:
    """预期失败：必须是本次受控 work 故障的失败现场（线程冲突等一律算失败）。"""
    result = _invoke(
        context.argv("session", "run", "--thread-id", FAIL_THREAD, "--seed", str(SEED), "--fail")
    )
    readings = _expect_error(result, hint="demo: work 节点故障")
    directory = thread_directory(context.home, FAIL_THREAD)
    state = load_state(directory)
    failure = load_failure(directory) or {}
    if (
        state.get("status") != "failed"
        or failure.get("phase") != "work"
        or failure.get("recoverable") is not True
    ):
        raise RuntimeError(
            "不是本次 work 故障的失败现场："
            f"status={state.get('status')!r} phase={failure.get('phase')!r} "
            f"recoverable={failure.get('recoverable')!r}"
        )
    return {**readings, "state": state.get("status"), "failure_phase": failure.get("phase")}


def _step_session_recover(context: _Context) -> dict[str, Any]:
    payload = _ok(_invoke(context.argv("session", "resume", FAIL_THREAD, "--recover")))
    return {"status": "ok", "state": payload["status"], "work_runs": payload["work_runs"]}


def _step_dag_validate(name: str) -> StepFn:
    def step(context: _Context) -> dict[str, Any]:
        payload = _ok(_invoke(context.argv("dag", "validate", "--spec", str(DAGS_DIR / name))))
        return {"status": "ok", "spec": name, "entry": payload["entry"], "nodes": len(payload["nodes"])}

    return step


def _step_dag_run(name: str) -> StepFn:
    def step(context: _Context) -> dict[str, Any]:
        payload = _ok(
            _invoke(
                context.argv(
                    "dag", "run", "--spec", str(DAGS_DIR / name), "--thread-id", DAG_THREADS[name]
                )
            )
        )
        return {"status": "ok", "spec": name, "events": payload["events"], "report": payload["report"]}

    return step


def _step_dag_inspect(context: _Context) -> dict[str, Any]:
    thread_id = DAG_THREADS[EXAMPLE_SPECS[0]]
    payload = _ok(_invoke(context.argv("dag", "inspect", thread_id)))
    return {"status": "ok", "thread_id": thread_id, "verdict": payload["verdict"], "report": payload["report"]}


def _step_review_run(context: _Context) -> dict[str, Any]:
    payload = _ok(
        _invoke(context.argv("review", "run", "--thread-id", REVIEW_THREAD, "--topic", "总剧本评审"))
    )
    return {"status": "ok", "state": payload["status"], "attempts": payload["attempts"]}


def _step_review_approve(context: _Context) -> dict[str, Any]:
    payload = _ok(_invoke(context.argv("review", "resume", REVIEW_THREAD, "--approve")))
    return {"status": "ok", "state": payload["status"]}


def _step_review_inspect(context: _Context) -> dict[str, Any]:
    payload = _ok(_invoke(context.argv("review", "inspect", REVIEW_THREAD)))
    return {"status": "ok", "state": payload["status"], "attempts": payload["attempts"]}


def _step_provider_list(context: _Context) -> dict[str, Any]:
    payload = _ok(_invoke(context.argv("provider", "list")))
    return {
        "status": "ok",
        "integrations": len(payload),
        "backends": sorted({item["backend"] for item in payload}),
    }


def _step_provider_status(name: str, *, logged_in: bool) -> StepFn:
    def step(context: _Context) -> dict[str, Any]:
        payload = _ok(_invoke(context.argv("provider", "status", name)))
        if payload["logged_in"] is not logged_in:
            raise RuntimeError(
                f"provider status {name}：预期 logged_in={logged_in}，实际 {payload['logged_in']}"
            )
        return {"status": "ok", "provider": payload["provider"], "logged_in": payload["logged_in"]}

    return step


def _step_provider_require(name: str) -> StepFn:
    def step(context: _Context) -> dict[str, Any]:
        payload = _ok(_invoke(context.argv("provider", "require", name)))
        return {"status": "ok", "provider": payload["provider"], "logged_in": payload["logged_in"]}

    return step


def _step_provider_require_missing(name: str) -> StepFn:
    """预期错误路径：未登录必须退出码 1、stdout 为空，且错误含登录指引。"""

    def step(context: _Context) -> dict[str, Any]:
        return _expect_error(_invoke(context.argv("provider", "require", name)), hint="opencode auth login")

    return step


# --- 剧本 --------------------------------------------------------------------


def steps() -> list[Step]:
    """总剧本步骤清单：顺序即依赖顺序，覆盖每个已实现子命令（demo 自身除外）。"""
    entries: list[Step] = [
        Step("graph engine", ("graph", "engine"), _step_engine),
        Step("graph run", ("graph", "run"), _step_graph_run),
        Step("graph run --fail", ("graph", "run"), _step_graph_fail),
        Step("graph parity", ("graph", "parity"), _step_graph_parity),
        Step("store seed", ("session", "run"), _step_store_seed),
        Step("store snapshot", ("store", "snapshot"), _step_store_snapshot),
        Step("store mutate", ("session", "resume"), _step_store_mutate),
        Step("store snapshot updated", ("store", "snapshot"), _step_store_snapshot),
        Step("store diff", ("store", "diff"), _step_store_diff),
        Step("store rollback", ("store", "rollback"), _step_store_rollback),
        Step("store history", ("store", "history"), _step_store_history),
        Step("store lock", ("store", "lock"), _step_store_lock),
        Step("store size", ("store", "size"), _step_store_size),
        Step("session run", ("session", "run"), _step_session_run),
        Step("session gate", ("session", "gate"), _step_session_gate),
        Step("session project", ("session", "project"), _step_session_project),
        Step("session resume --approve", ("session", "resume"), _step_session_approve),
        Step("session reject seed", ("session", "run"), _step_session_reject_seed),
        Step("session resume --reject", ("session", "resume"), _step_session_reject),
        Step("session auto-approve", ("session", "auto-approve"), _step_session_auto_approve),
        Step("session inspect", ("session", "inspect"), _step_session_inspect),
        Step("session run --fail", ("session", "run"), _step_session_fail),
        Step("session resume --recover", ("session", "resume"), _step_session_recover),
    ]
    for name in SPECS:
        entries.append(Step(f"dag validate {name}", ("dag", "validate"), _step_dag_validate(name)))
    for name in SPECS:
        entries.append(Step(f"dag run {name}", ("dag", "run"), _step_dag_run(name)))
    entries.extend(
        [
            Step("dag inspect", ("dag", "inspect"), _step_dag_inspect),
            Step("review run", ("review", "run"), _step_review_run),
            Step("review resume --approve", ("review", "resume"), _step_review_approve),
            Step("review inspect", ("review", "inspect"), _step_review_inspect),
            Step("provider list", ("provider", "list"), _step_provider_list),
            Step(
                "provider status opencode-go",
                ("provider", "status"),
                _step_provider_status("opencode-go", logged_in=True),
            ),
            Step(
                "provider status opencode",
                ("provider", "status"),
                _step_provider_status("opencode", logged_in=False),
            ),
            Step(
                "provider require opencode-go",
                ("provider", "require"),
                _step_provider_require("opencode-go"),
            ),
            Step(
                "provider require opencode",
                ("provider", "require"),
                _step_provider_require_missing("opencode"),
            ),
        ]
    )
    return entries


def _run_script(context: _Context) -> dict[str, Any]:
    """按顺序跑完剧本；首个非预期失败即停并标出步骤。"""
    results: list[dict[str, Any]] = []
    for step in steps():
        try:
            readings = step.action(context)
        except Exception as exc:  # noqa: BLE001 - 总剧本要把任何失败折进摘要
            results.append({"step": step.name, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
            return {
                "ok": False,
                "home": str(context.home),
                "engine": context.engine or "auto",
                "failed_step": step.name,
                "steps": results,
            }
        results.append({"step": step.name, **readings})
    return {"ok": True, "home": str(context.home), "engine": context.engine or "auto", "steps": results}


def _cmd_demo(args: argparse.Namespace) -> int:
    """跑总剧本：`--home` 缺省时每次新建独立临时目录；单个 JSON 摘要。"""
    home = args.home if args.home is not None else Path(tempfile.mkdtemp(prefix="full-demo-"))
    summary = _run_script(_Context(home=home, engine=args.engine))
    emit_json(summary)
    return 0 if summary["ok"] else 1


def register(subparsers: SubParsers) -> None:
    demo = subparsers.add_parser("demo", help="总剧本：串起全部子命令（--home 缺省用临时目录）")
    demo.set_defaults(func=_cmd_demo)
