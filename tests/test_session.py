"""会话编排：run / resume / recover / 失败快照 / 冲突 / 自动审批。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from loop_graph_core.clock import FixedClock
from loop_graph_core.graph import END, GraphSpec, StateValidationError
from loop_graph_core.session import (
    RecoverRefusedError,
    SessionError,
    ThreadNotFoundError,
    ThreadStateError,
    inspect_thread,
    project,
    resume_thread,
    run_thread,
)
from loop_graph_core.store import (
    ThreadConflictError,
    load_failure,
    load_history,
    load_state,
    save_state,
    thread_dir,
)

CLOCK = FixedClock(datetime(2026, 12, 18, 3, 0, 0, tzinfo=timezone.utc))
ALLOWED = {
    "thread_id",
    "entry_mode",
    "status",
    "phase",
    "events",
    "n",
    "fail",
    "recover_phase",
    "gate_note",
}


def entry(state):
    mode = state.get("entry_mode", "run")
    if mode == "recover":
        # 人已修复失败原因：清掉故障开关。
        return {"status": "running", "fail": False}
    if mode in ("approve", "reject"):
        return {"status": "awaiting_approval"}
    return {"status": "running"}


def work(state):
    if state.get("fail"):
        raise RuntimeError("boom: work failed")
    return {"n": state.get("n", 0) + 1, "status": "awaiting_approval"}


def finalize(state):
    return {"status": "done"}


def route_entry(state):
    if state.get("status") == "failed":
        return END
    mode = state.get("entry_mode", "run")
    if mode == "approve":
        return "finalize"
    if mode in ("run", "reject", "recover"):
        return "work"
    return END


def build_spec() -> GraphSpec:
    return GraphSpec(
        entry="entry",
        nodes={"entry": entry, "work": work, "finalize": finalize},
        edges={"work": END, "finalize": END},
        conditional_edges={"entry": route_entry},
    )


def run(home, thread_id="t1", *, initial=None, **kwargs):
    return run_thread(
        build_spec(),
        {"thread_id": thread_id, "entry_mode": "run", **(initial or {})},
        home=home,
        thread_id=thread_id,
        clock=CLOCK,
        max_steps=16,
        allowed_keys=ALLOWED,
        **kwargs,
    )


def test_run_persists_state_and_snapshot(tmp_path):
    final = run(tmp_path)
    assert final["status"] == "awaiting_approval"
    directory = thread_dir(tmp_path, "t1")
    assert load_state(directory)["n"] == 1
    history = load_history(directory)
    assert [item["n"] for item in history] == [1]
    assert history[0]["phase"] == "work"


def test_run_refuses_existing_thread(tmp_path):
    run(tmp_path)
    with pytest.raises(ThreadConflictError):
        run(tmp_path)


def test_failure_snapshot_then_recover(tmp_path):
    with pytest.raises(RuntimeError, match="boom"):
        run(tmp_path, initial={"fail": True})

    directory = thread_dir(tmp_path, "t1")
    state = load_state(directory)
    assert state["status"] == "failed"
    assert state["phase"] == "work"
    failure = load_failure(directory)
    assert failure["error"] == "node_error"
    assert failure["recoverable"] is True
    assert failure["recover_count"] == 0
    assert failure["phase"] == "work"
    assert load_history(directory) == []  # 运行失败不登记快照

    final = resume_thread(
        build_spec(),
        "t1",
        home=tmp_path,
        clock=CLOCK,
        decision="recover",
        max_steps=16,
        allowed_keys=ALLOWED,
        recoverable_phases=("work",),
    )
    assert final["status"] == "awaiting_approval"
    assert final["n"] == 1


def test_recover_refused_for_non_recoverable_failure(tmp_path):
    spec = GraphSpec(entry="loop", nodes={"loop": lambda s: {"n": s.get("n", 0) + 1}}, edges={"loop": "loop"})
    with pytest.raises(Exception, match="recursion_limit"):
        run_thread(spec, {"thread_id": "t1"}, home=tmp_path, thread_id="t1", clock=CLOCK, max_steps=3)
    failure = load_failure(thread_dir(tmp_path, "t1"))
    assert failure["error"] == "recursion_limit"
    assert failure["recoverable"] is False

    with pytest.raises(RecoverRefusedError):
        resume_thread(
            spec,
            "t1",
            home=tmp_path,
            clock=CLOCK,
            decision="recover",
            max_steps=3,
        )


def test_recover_refused_when_phase_not_allowed(tmp_path):
    with pytest.raises(RuntimeError):
        run(tmp_path, initial={"fail": True})
    with pytest.raises(RecoverRefusedError):
        resume_thread(
            build_spec(),
            "t1",
            home=tmp_path,
            clock=CLOCK,
            decision="recover",
            max_steps=16,
            recoverable_phases=("gate",),
        )


def test_approve_and_reject_require_awaiting_approval(tmp_path):
    run(tmp_path)
    final = resume_thread(
        build_spec(), "t1", home=tmp_path, clock=CLOCK, decision="approve", max_steps=16
    )
    assert final["status"] == "done"
    with pytest.raises(ThreadStateError):
        resume_thread(build_spec(), "t1", home=tmp_path, clock=CLOCK, decision="approve", max_steps=16)


def test_reject_records_note_and_reruns(tmp_path):
    run(tmp_path)
    final = resume_thread(
        build_spec(),
        "t1",
        home=tmp_path,
        clock=CLOCK,
        decision="reject",
        note="证据不足",
        max_steps=16,
        allowed_keys=ALLOWED,
    )
    assert final["n"] == 2
    assert final["gate_note"] == "证据不足"


def test_resume_missing_thread(tmp_path):
    with pytest.raises(ThreadNotFoundError):
        resume_thread(build_spec(), "nope", home=tmp_path, clock=CLOCK, decision="approve", max_steps=16)


def test_auto_approve_reaches_done(tmp_path):
    final = run(tmp_path, auto_approve=True)
    assert final["status"] == "done"


def test_business_error_keeps_snapshot_and_no_failure(tmp_path):
    with pytest.raises(RuntimeError, match="boom"):
        run(
            tmp_path,
            initial={"fail": True},
            business_errors=(RuntimeError,),
        )
    directory = thread_dir(tmp_path, "t1")
    assert load_state(directory)["status"] == "failed"
    assert load_failure(directory) is None
    assert len(load_history(directory)) == 1


def test_inspect_and_project(tmp_path):
    run(tmp_path)
    summary = inspect_thread(tmp_path, "t1", fields=("status", "thread_id", "n"))
    assert summary == {"status": "awaiting_approval", "thread_id": "t1", "n": 1, "events": ["entry", "work"]}
    assert project({"a": 1}, ("a", "b")) == {"a": 1, "b": None}


def test_inspect_history(tmp_path):
    run(tmp_path)
    summary = inspect_thread(tmp_path, "t1", history=True)
    assert summary["current"] == 1
    assert [item["n"] for item in summary["iterations"]] == [1]


def test_gate_writes_into_runtime_app_dir(tmp_path):
    from loop_graph_core.gate import entry_node
    from loop_graph_core.runtime import Runtime
    from loop_graph_core.testing import FakeInteraction

    runtime = Runtime(
        home=tmp_path, clock=CLOCK, interaction=FakeInteraction(), app_dir=".my-app"
    )
    directory = thread_dir(tmp_path, "t1", app_dir=".my-app")
    directory.mkdir(parents=True)
    update = entry_node({"thread_id": "t1", "entry_mode": "run"}, runtime)
    assert update["status"] == "running"
    assert (directory / "entry.json").is_file()


def test_persistable_state_drops_private_and_rejects_objects():
    from loop_graph_core.session import persistable_state

    assert persistable_state({"a": 1, "_llm": object()}) == {"a": 1}
    with pytest.raises(SessionError, match="bad"):
        persistable_state({"bad": object()})


def test_private_state_keys_are_not_persisted(tmp_path):
    def work_with_private(state):
        return {"n": state.get("n", 0) + 1, "_llm": object(), "status": "awaiting_approval"}

    spec = GraphSpec(
        entry="entry",
        nodes={"entry": entry, "work": work_with_private, "finalize": finalize},
        edges={"work": END, "finalize": END},
        conditional_edges={"entry": route_entry},
    )
    final = run_thread(
        spec,
        {"thread_id": "t1", "entry_mode": "run"},
        home=tmp_path,
        thread_id="t1",
        clock=CLOCK,
        max_steps=16,
    )
    assert "_llm" in final
    assert "_llm" not in load_state(thread_dir(tmp_path, "t1"))


# --- 并行超步的失败与恢复（#37，契约见 15-native-parallel-adr.md §2.2）---------------

PARALLEL_ALLOWED = {
    "thread_id",
    "entry_mode",
    "recover_phase",
    "status",
    "phase",
    "events",
    "fail",
    "branched",
    "left",
    "right",
    "joined",
}


def build_parallel_spec() -> GraphSpec:
    """并行链：entry → fan →(left, right) → join；right 在 fail 时失败。

    recover 时 entry 清掉故障开关并按 `recover_phase` 直接回到目标节点。
    """

    def entry(state):
        if state.get("entry_mode") == "recover":
            return {"status": "running", "fail": False}
        return {"status": "running"}

    def route_entry(state):
        if state.get("entry_mode") == "recover" and state.get("recover_phase"):
            return state["recover_phase"]
        return "fan"

    def fan(state):
        return {"branched": True}

    def left(state):
        return {"left": 1}

    def right(state):
        if state.get("fail"):
            raise RuntimeError("boom: right failed")
        return {"right": 1}

    def join(state):
        return {"joined": state.get("left", 0) + state.get("right", 0)}

    return GraphSpec(
        entry="entry",
        nodes={"entry": entry, "fan": fan, "left": left, "right": right, "join": join},
        conditional_edges={"entry": route_entry},
        parallel_edges={"fan": ("left", "right")},
        edges={"left": "join", "right": "join", "join": END},
    )


def run_parallel(tmp_path, *, fail=True):
    return run_thread(
        build_parallel_spec(),
        {"thread_id": "t1", "entry_mode": "run", "fail": fail},
        home=tmp_path,
        thread_id="t1",
        clock=CLOCK,
        max_steps=16,
        allowed_keys=PARALLEL_ALLOWED,
    )


def test_parallel_failure_snapshot_then_recover(tmp_path):
    """并行超步失败 → failure.json 完整 → recover 重放整个失败超步（与无故障成功一致）。"""
    with pytest.raises(RuntimeError, match="boom: right failed"):
        run_parallel(tmp_path)

    directory = thread_dir(tmp_path, "t1")
    state = load_state(directory)
    assert state["status"] == "failed"
    assert state["phase"] == "right"  # 失败节点
    assert "left" not in state  # 半超步失败：成功分支的写入不落盘（原子性）
    assert state["events"] == ["entry", "fan"]  # events 停在失败超步之前
    assert state["frontier"] == ["left", "right"]  # 失败超步名单（recover 重放入口）
    assert state["frontier_source"] == ["fan"]  # 真实执行位置，不靠反查

    failure = load_failure(directory)
    assert set(failure) == {
        "phase",
        "error",
        "recoverable",
        "recover_count",
        "traceback",
        "dirty_artifacts",
        "timestamp",
    }
    assert failure["phase"] == "right"
    assert failure["error"] == "node_error"
    assert failure["recoverable"] is True
    assert failure["recover_count"] == 0
    assert failure["dirty_artifacts"] == []
    assert "boom: right failed" in failure["traceback"]

    final = resume_thread(
        build_parallel_spec(),
        "t1",
        home=tmp_path,
        clock=CLOCK,
        decision="recover",
        max_steps=16,
        allowed_keys=PARALLEL_ALLOWED,
        recoverable_phases=("right",),
    )
    assert final["status"] == "running"
    # 整个失败超步被重放：left 与 right 都重跑，结果与无故障成功一致。
    assert final["joined"] == 2
    assert final["left"] == 1 and final["right"] == 1
    assert "left" in final["events"] and "right" in final["events"]
    # 失败前的事件保留，恢复后从 entry 继续记账。
    assert final["events"] == ["entry", "fan", "entry", "fan", "left", "right", "join"]


def test_parallel_recover_refused_outside_whitelist(tmp_path):
    with pytest.raises(RuntimeError, match="boom: right failed"):
        run_parallel(tmp_path)
    with pytest.raises(RecoverRefusedError, match="recover 目标 phase 非法"):
        resume_thread(
            build_parallel_spec(),
            "t1",
            home=tmp_path,
            clock=CLOCK,
            decision="recover",
            max_steps=16,
            allowed_keys=PARALLEL_ALLOWED,
            recoverable_phases=("join",),
        )


def test_parallel_ambiguous_write_failure_state_is_atomic(tmp_path):
    """票面 M3：并行歧义写先于递归边界落定，failed state 不含本超步的分支写入。"""

    def writer(name, value):
        def run(state):
            return {"k": value}

        return run

    spec = GraphSpec(
        entry="a",
        nodes={"a": writer("a", 1), "b": writer("b", 2)},
        parallel_edges={"a": ("a", "b")},
    )
    with pytest.raises(StateValidationError, match="并行写同键"):
        run_thread(spec, {"thread_id": "t1"}, home=tmp_path, thread_id="t1", clock=CLOCK, max_steps=2)

    directory = thread_dir(tmp_path, "t1")
    state = load_state(directory)
    assert state["status"] == "failed"
    assert state["k"] == 1  # 第 1 超步的写入保留
    assert state["events"] == ["a"]  # 第 2 超步整批作废
    assert state["phase"] == "a"
    failure = load_failure(directory)
    assert failure["error"] == "schema_invalid"
    assert failure["recoverable"] is False


# --- 旧检查点（无 frontier_source）的 recover 口径（审计 C01）-----------------------


def build_twin_source_spec() -> GraphSpec:
    """两个 fan-out 源拥有相同目标集合：z 实际执行，a 从未执行。"""

    def boom(state):
        raise RuntimeError("boom: b")

    return GraphSpec(
        entry="z",
        nodes={"z": lambda s: {}, "a": lambda s: {}, "x": lambda s: {}, "b": boom},
        parallel_edges={"z": ("x", "b"), "a": ("x", "b")},
        edges={"x": END, "b": END},
    )


def test_parallel_recover_records_real_source(tmp_path):
    """新检查点：失败现场记录真实执行源 z（而不是目标集合相同的 a）。"""
    with pytest.raises(RuntimeError, match="boom: b"):
        run_thread(build_twin_source_spec(), {"thread_id": "t1"}, home=tmp_path, thread_id="t1", clock=CLOCK, max_steps=8)
    state = load_state(thread_dir(tmp_path, "t1"))
    assert state["frontier"] == ["b", "x"]
    assert state["frontier_source"] == ["z"]


def test_parallel_recover_old_checkpoint_ambiguous_is_refused(tmp_path):
    """旧检查点没有 frontier_source：反查歧义 → RecoverRefusedError，不猜。"""
    with pytest.raises(RuntimeError, match="boom: b"):
        run_thread(build_twin_source_spec(), {"thread_id": "t1"}, home=tmp_path, thread_id="t1", clock=CLOCK, max_steps=8)
    directory = thread_dir(tmp_path, "t1")
    state = load_state(directory)
    state.pop("frontier_source")  # 模拟 0.4 之前的检查点
    save_state(directory, state)
    with pytest.raises(RecoverRefusedError, match="无法唯一确定"):
        resume_thread(
            build_twin_source_spec(),
            "t1",
            home=tmp_path,
            clock=CLOCK,
            decision="recover",
            max_steps=8,
        )


def test_parallel_recover_old_checkpoint_unique_is_allowed(tmp_path):
    """旧检查点反查唯一时仍允许自动恢复。"""
    with pytest.raises(RuntimeError, match="boom: right failed"):
        run_parallel(tmp_path)
    directory = thread_dir(tmp_path, "t1")
    state = load_state(directory)
    state.pop("frontier_source")  # 模拟 0.4 之前的检查点
    save_state(directory, state)
    final = resume_thread(
        build_parallel_spec(),
        "t1",
        home=tmp_path,
        clock=CLOCK,
        decision="recover",
        max_steps=16,
        allowed_keys=PARALLEL_ALLOWED,
        recoverable_phases=("right",),
    )
    assert final["joined"] == 2
