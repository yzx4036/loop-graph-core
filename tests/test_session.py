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
    FAILURE_FILE,
    StateTooLargeError,
    ThreadConflictError,
    load_failure,
    load_history,
    load_state,
    save_failure,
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
    "failure",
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
    "failure",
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
        "id",
        "phase",
        "error",
        "recoverable",
        "recover_count",
        "traceback",
        "dirty_artifacts",
        "timestamp",
    }
    assert failure["id"] == state["failure"]["id"]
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


# --- 恢复与失败一致性（#47：审计 C03 / C04 / G04 / G06）-----------------------


def test_failure_authorization_survives_diagnostic_write_failure(tmp_path, monkeypatch):
    """C03：failure.json 只是诊断副本；写失败时 recover 仍可用（授权随 state 原子提交）。"""
    from loop_graph_core import session as session_mod

    def unwritable(*args, **kwargs):
        raise OSError("failure.json unwritable")

    monkeypatch.setattr(session_mod, "save_failure", unwritable)
    with pytest.raises(RuntimeError, match="boom"):
        run(tmp_path, initial={"fail": True})

    directory = thread_dir(tmp_path, "t1")
    assert load_failure(directory) is None  # 诊断副本没写成
    state = load_state(directory)
    assert state["status"] == "failed"
    assert state["failure"]["phase"] == "work"
    assert state["failure"]["recoverable"] is True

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


def test_stale_failure_json_is_not_used_for_recovery(tmp_path):
    """C03：state 元数据是恢复授权真源，旧 failure.json 不被误认作本次失败。"""
    with pytest.raises(RuntimeError, match="boom"):
        run(tmp_path, initial={"fail": True})
    directory = thread_dir(tmp_path, "t1")
    stale = load_failure(directory)
    assert stale["phase"] == "work"
    # 旧记录（另一条失败谱系）已达 recover 上限：若被误认，本次 recover 会被拒。
    stale["recover_count"] = 2
    save_failure(directory, stale)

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


def _gate_parallel_spec(runtime):
    """标准 gate 入口 + 并行分支：entry 依据 recover_phase 回到目标。"""
    from functools import partial

    from loop_graph_core.gate import entry_node

    def route_entry(state):
        if state.get("entry_mode") == "recover":
            return state.get("recover_phase") or END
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
        nodes={
            "entry": partial(entry_node, runtime=runtime),
            "fan": fan,
            "left": left,
            "right": right,
            "join": join,
        },
        conditional_edges={"entry": route_entry},
        parallel_edges={"fan": ("left", "right")},
        edges={"left": "join", "right": "join", "join": END},
    )


def test_parallel_recover_with_gate_accepts_failed_branch_whitelist(tmp_path):
    """C04：只把失败分支列进白名单时，entry gate 不因重放目标（fan）拒绝。"""
    from loop_graph_core.runtime import Runtime
    from loop_graph_core.testing import FakeInteraction

    runtime = Runtime(home=tmp_path, clock=CLOCK, interaction=FakeInteraction())
    with pytest.raises(RuntimeError, match="boom: right failed"):
        run_thread(
            _gate_parallel_spec(runtime),
            {"thread_id": "t1", "entry_mode": "run", "fail": True},
            home=tmp_path,
            thread_id="t1",
            clock=CLOCK,
            max_steps=16,
            allowed_keys=PARALLEL_ALLOWED,
        )
    # 人已修好故障原因。
    directory = thread_dir(tmp_path, "t1")
    state = load_state(directory)
    state["fail"] = False
    save_state(directory, state)

    final = resume_thread(
        _gate_parallel_spec(runtime),
        "t1",
        home=tmp_path,
        clock=CLOCK,
        decision="recover",
        max_steps=16,
        allowed_keys=PARALLEL_ALLOWED,
        recoverable_phases=("right",),  # 只授权失败分支
    )
    assert final["joined"] == 2
    assert final["failure"]["recover_count"] == 1  # entry 的计数随 state 回写


def test_parallel_recover_unauthorized_replay_source_is_refused(tmp_path):
    """C04：「重放源授权」独立于「失败节点授权」。"""
    with pytest.raises(RuntimeError, match="boom: right failed"):
        run_parallel(tmp_path)
    with pytest.raises(RecoverRefusedError, match="重放源不在白名单"):
        resume_thread(
            build_parallel_spec(),
            "t1",
            home=tmp_path,
            clock=CLOCK,
            decision="recover",
            max_steps=16,
            allowed_keys=PARALLEL_ALLOWED,
            recoverable_phases=("right",),
            replay_sources=("other",),
        )


def test_snapshot_failure_after_success_marks_thread_failed(tmp_path, monkeypatch):
    """G04：成功后快照失败不得留下「已跑完且可再次 resume」的状态（防重复执行）。"""
    from loop_graph_core import session as session_mod

    calls: list[int] = []

    def counting_work(state):
        calls.append(1)
        return {"n": state.get("n", 0) + 1, "status": "awaiting_approval"}

    spec = GraphSpec(
        entry="entry",
        nodes={"entry": entry, "work": counting_work, "finalize": finalize},
        edges={"work": END, "finalize": END},
        conditional_edges={"entry": route_entry},
    )

    def sabotage(*args, **kwargs):
        raise OSError("snapshot directory corrupted")

    monkeypatch.setattr(session_mod, "save_snapshot", sabotage)
    with pytest.raises(OSError, match="corrupted"):
        run_thread(
            spec,
            {"thread_id": "t1", "entry_mode": "run"},
            home=tmp_path,
            thread_id="t1",
            clock=CLOCK,
            max_steps=16,
            allowed_keys=ALLOWED,
        )

    directory = thread_dir(tmp_path, "t1")
    state = load_state(directory)
    assert state["status"] == "failed"  # 不再是可重入的成功态
    assert state["failure"]["error"] == "snapshot_error"
    assert state["failure"]["recoverable"] is False
    with pytest.raises(RecoverRefusedError):
        resume_thread(spec, "t1", home=tmp_path, clock=CLOCK, decision="recover", max_steps=16, allowed_keys=ALLOWED)
    assert len(calls) == 1  # 业务节点没有重复执行


def test_business_failure_snapshot_error_keeps_original_exception(tmp_path, monkeypatch):
    """G04：业务失败分支的快照异常不得吞掉原始业务异常。"""
    from loop_graph_core import session as session_mod

    class BizError(RuntimeError):
        pass

    def fail(state):
        raise BizError("business boom")

    spec = GraphSpec(entry="fail", nodes={"fail": fail}, edges={"fail": END})

    def sabotage(*args, **kwargs):
        raise OSError("snapshot directory corrupted")

    monkeypatch.setattr(session_mod, "save_snapshot", sabotage)
    with pytest.raises(BizError, match="business boom"):
        run_thread(
            spec,
            {"thread_id": "t1"},
            home=tmp_path,
            thread_id="t1",
            clock=CLOCK,
            max_steps=8,
            business_errors=(BizError,),
        )


def test_entry_recover_default_has_no_phase_restriction(tmp_path):
    """G06：entry 的 recoverable_phases 缺省 None = 不限制（与 session 的空白名单同口径）。"""
    from loop_graph_core.gate import entry_node
    from loop_graph_core.runtime import Runtime
    from loop_graph_core.testing import FakeInteraction

    runtime = Runtime(home=tmp_path, clock=CLOCK, interaction=FakeInteraction())
    update = entry_node(
        {"thread_id": "t1", "entry_mode": "recover", "status": "failed", "recover_phase": "work"},
        runtime,
    )
    assert update["status"] == "running"


def test_entry_recover_explicit_whitelist_rejects(tmp_path):
    from loop_graph_core.gate import entry_node
    from loop_graph_core.runtime import Runtime
    from loop_graph_core.testing import FakeInteraction

    runtime = Runtime(home=tmp_path, clock=CLOCK, interaction=FakeInteraction())
    update = entry_node(
        {"thread_id": "t1", "entry_mode": "recover", "status": "failed", "recover_phase": "work"},
        runtime,
        recoverable_phases=("gate",),
    )
    assert update["status"] == "failed"


def test_session_recover_default_has_no_phase_restriction(tmp_path):
    """G06：session 的空白名单同样 = 不限制（与 entry 同口径）。"""
    with pytest.raises(RuntimeError, match="boom"):
        run(tmp_path, initial={"fail": True})
    final = resume_thread(build_spec(), "t1", home=tmp_path, clock=CLOCK, decision="recover", max_steps=16, allowed_keys=ALLOWED)
    assert final["status"] == "awaiting_approval"


# --- 恢复路径的失败分支（T01：session 覆盖补强）---------------------------------


def test_resume_rejects_invalid_decision(tmp_path):
    run(tmp_path)
    with pytest.raises(ValueError, match="非法 decision"):
        resume_thread(build_spec(), "t1", home=tmp_path, clock=CLOCK, decision="nope", max_steps=16)


def test_recover_without_authorization_is_refused(tmp_path):
    """failed 但既无 state 元数据也无 failure.json：拒绝恢复，不 invoke。"""
    directory = thread_dir(tmp_path, "t1")
    save_state(directory, {"thread_id": "t1", "status": "failed", "phase": "work"})
    with pytest.raises(RecoverRefusedError, match="failure.json 缺失"):
        resume_thread(build_spec(), "t1", home=tmp_path, clock=CLOCK, decision="recover", max_steps=16)


def test_recover_count_limit_is_enforced(tmp_path):
    """同一失败谱系最多 recover 两次：计数随 state 元数据承接。"""
    from loop_graph_core.runtime import Runtime
    from loop_graph_core.testing import FakeInteraction

    runtime = Runtime(home=tmp_path, clock=CLOCK, interaction=FakeInteraction())
    with pytest.raises(RuntimeError, match="boom: work"):
        run_thread(
            _gate_spec(runtime),
            {"thread_id": "t1", "entry_mode": "run", "fail": True},
            home=tmp_path,
            thread_id="t1",
            clock=CLOCK,
            max_steps=16,
            allowed_keys=GATE_ALLOWED,
        )
    for attempt in (1, 2):
        with pytest.raises(RuntimeError, match="boom: work"):
            _resume_gate(runtime, tmp_path)
        assert load_state(thread_dir(tmp_path, "t1"))["failure"]["recover_count"] == attempt
    with pytest.raises(RecoverRefusedError, match="次数已达上限"):
        _resume_gate(runtime, tmp_path)


def test_inspect_missing_thread(tmp_path):
    with pytest.raises(ThreadNotFoundError):
        inspect_thread(tmp_path, "nope")


def test_negative_recover_count_in_state_is_refused(tmp_path):
    """M5：新格式元数据里的负 recover_count 直接拒绝（不 invoke）。"""
    with pytest.raises(RuntimeError, match="boom"):
        run(tmp_path, initial={"fail": True})
    directory = thread_dir(tmp_path, "t1")
    state = load_state(directory)
    state["failure"]["recover_count"] = -1
    save_state(directory, state)
    with pytest.raises(RecoverRefusedError, match="失败元数据无效"):
        resume_thread(
            build_spec(),
            "t1",
            home=tmp_path,
            clock=CLOCK,
            decision="recover",
            max_steps=16,
            allowed_keys=ALLOWED,
            recoverable_phases=("work",),
        )


def test_negative_recover_count_in_legacy_failure_json_is_refused(tmp_path):
    """M5：旧格式 failure.json 的负计数同样拒绝；非负旧检查点行为不变。"""
    with pytest.raises(RuntimeError, match="boom"):
        run(tmp_path, initial={"fail": True})
    directory = thread_dir(tmp_path, "t1")
    state = load_state(directory)
    state.pop("failure")
    save_state(directory, state)
    legacy = load_failure(directory)
    legacy.pop("id")
    legacy["recover_count"] = -1
    save_failure(directory, legacy)
    with pytest.raises(RecoverRefusedError, match="recover_count"):
        resume_thread(
            build_spec(),
            "t1",
            home=tmp_path,
            clock=CLOCK,
            decision="recover",
            max_steps=16,
            allowed_keys=ALLOWED,
            recoverable_phases=("work",),
        )


def test_snapshot_meta_callable_is_applied(tmp_path):
    """snapshot_meta 可以是函数：拿到最终 state，返回值并入 history 条目。"""

    def meta(state):
        return {"status": state.get("status")}

    run(tmp_path, snapshot_meta=meta)
    entry = load_history(thread_dir(tmp_path, "t1"))[0]
    assert entry["status"] == "awaiting_approval"


# --- 对抗审查 must_fix（#47 二轮：M1–M4）----------------------------------------


def test_business_failure_does_not_inherit_recovery_authorization(tmp_path):
    """M1：业务失败绑定当前失败并 fail closed，不继承旧的 recoverable 元数据。"""

    class BizError(RuntimeError):
        pass

    def work(state):
        if state.get("fail"):
            raise RuntimeError("boom: work")
        return {"n": state.get("n", 0) + 1, "status": "awaiting_approval"}

    def finalize_boom(state):
        raise BizError("business boom")

    spec = GraphSpec(
        entry="entry",
        nodes={"entry": entry, "work": work, "finalize": finalize_boom},
        edges={"work": END, "finalize": END},
        conditional_edges={"entry": route_entry},
    )
    with pytest.raises(RuntimeError, match="boom: work"):
        run_thread(
            spec,
            {"thread_id": "t1", "entry_mode": "run", "fail": True},
            home=tmp_path,
            thread_id="t1",
            clock=CLOCK,
            max_steps=16,
            allowed_keys=ALLOWED,
        )
    directory = thread_dir(tmp_path, "t1")
    old = load_failure(directory)
    assert old["recoverable"] is True

    # 先成功恢复一次：旧的可恢复元数据仍留在 state 里。
    recovered = resume_thread(
        spec,
        "t1",
        home=tmp_path,
        clock=CLOCK,
        decision="recover",
        max_steps=16,
        allowed_keys=ALLOWED,
        recoverable_phases=("work",),
    )
    assert recovered["status"] == "awaiting_approval"
    assert load_state(directory)["failure"]["recoverable"] is True

    # 再让 approve invoke 抛业务异常：新失败必须 fail closed。
    with pytest.raises(BizError, match="business boom"):
        resume_thread(
            spec,
            "t1",
            home=tmp_path,
            clock=CLOCK,
            decision="approve",
            max_steps=16,
            allowed_keys=ALLOWED,
            business_errors=(BizError,),
        )
    state = load_state(directory)
    assert state["status"] == "failed"
    assert state["failure"]["recoverable"] is False  # 不继承旧授权
    assert state["failure"]["id"] != old["id"]  # 绑定的是新失败
    assert load_failure(directory)["id"] == old["id"]  # 业务失败不写 failure.json
    with pytest.raises(RecoverRefusedError, match="不可恢复"):
        resume_thread(spec, "t1", home=tmp_path, clock=CLOCK, decision="recover", max_steps=16, allowed_keys=ALLOWED)


def test_empty_failure_metadata_is_refused_not_treated_as_old(tmp_path):
    """M2：failure 键存在但无效 → 拒绝恢复，不回退旧格式。"""
    with pytest.raises(RuntimeError, match="boom"):
        run(tmp_path, initial={"fail": True})
    directory = thread_dir(tmp_path, "t1")
    state = load_state(directory)
    state["failure"] = {}  # 键存在但无效
    save_state(directory, state)
    with pytest.raises(RecoverRefusedError, match="失败元数据无效"):
        resume_thread(build_spec(), "t1", home=tmp_path, clock=CLOCK, decision="recover", max_steps=16, allowed_keys=ALLOWED)


def test_missing_metadata_with_new_format_json_is_refused(tmp_path):
    """M2：state 缺失败元数据、failure.json 却是带 id 的新格式 → 拒绝恢复。"""
    with pytest.raises(RuntimeError, match="boom"):
        run(tmp_path, initial={"fail": True})
    directory = thread_dir(tmp_path, "t1")
    state = load_state(directory)
    state.pop("failure")
    save_state(directory, state)
    with pytest.raises(RecoverRefusedError, match="新格式"):
        resume_thread(build_spec(), "t1", home=tmp_path, clock=CLOCK, decision="recover", max_steps=16, allowed_keys=ALLOWED)


def test_missing_metadata_with_old_format_json_still_recovers(tmp_path):
    """M2：真正的旧检查点（无 failure 键 + 无 id 的旧记录）仍可恢复。"""
    with pytest.raises(RuntimeError, match="boom"):
        run(tmp_path, initial={"fail": True})
    directory = thread_dir(tmp_path, "t1")
    state = load_state(directory)
    state.pop("failure")
    save_state(directory, state)
    legacy = load_failure(directory)
    legacy.pop("id")
    save_failure(directory, legacy)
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


def _gate_spec(runtime):
    """标准 gate 入口的顺序图：recover 时 entry 会把计数回写 state 与诊断文件。"""
    from functools import partial

    from loop_graph_core.gate import entry_node

    def route_entry(state):
        if state.get("entry_mode") == "recover":
            return state.get("recover_phase") or END
        return "work"

    def work(state):
        if state.get("fail"):
            raise RuntimeError("boom: work")
        return {"status": "awaiting_approval", "n": state.get("n", 0) + 1}

    return GraphSpec(
        entry="entry",
        nodes={"entry": partial(entry_node, runtime=runtime), "work": work},
        conditional_edges={"entry": route_entry},
        edges={"work": END},
    )


def _run_gate_spec(tmp_path):
    """跑一次带 gate 的失败，返回 (runtime, directory, state)。"""
    from loop_graph_core.runtime import Runtime
    from loop_graph_core.testing import FakeInteraction

    runtime = Runtime(home=tmp_path, clock=CLOCK, interaction=FakeInteraction())
    with pytest.raises(RuntimeError, match="boom: work"):
        run_thread(
            _gate_spec(runtime),
            {"thread_id": "t1", "entry_mode": "run", "fail": True},
            home=tmp_path,
            thread_id="t1",
            clock=CLOCK,
            max_steps=16,
            allowed_keys=GATE_ALLOWED,
        )
    directory = thread_dir(tmp_path, "t1")
    return runtime, directory, load_state(directory)


def _resume_gate(runtime, tmp_path, *, max_recover=2):
    return resume_thread(
        _gate_spec(runtime),
        "t1",
        home=tmp_path,
        clock=CLOCK,
        decision="recover",
        max_steps=16,
        allowed_keys=GATE_ALLOWED,
        recoverable_phases=("work",),
        max_recover=max_recover,
    )


GATE_ALLOWED = {
    "thread_id",
    "entry_mode",
    "recover_phase",
    "status",
    "phase",
    "events",
    "failure",
    "fail",
    "n",
}


def test_recover_diagnostic_record_matches_state_metadata(tmp_path):
    """M3：诊断记录核心字段与 state.failure 一致，旧记录不得伪装成当前失败。"""
    runtime, directory, state = _run_gate_spec(tmp_path)
    save_failure(
        directory,
        {
            "id": 99,
            "phase": "other",
            "error": "other_error",
            "recoverable": True,
            "recover_count": 0,
            "traceback": "old traceback",
            "dirty_artifacts": [],
            "timestamp": "old",
        },
    )
    state["fail"] = False
    save_state(directory, state)

    _resume_gate(runtime, tmp_path)
    failure = load_failure(directory)
    meta = state["failure"]
    assert (failure["id"], failure["phase"], failure["error"], failure["recoverable"]) == (
        meta["id"],
        meta["phase"],
        meta["error"],
        meta["recoverable"],
    )
    assert failure["recover_count"] == 1
    assert failure["traceback"] == ""  # 旧记录的诊断内容不冒充当前失败


def test_recover_diagnostic_record_rebuilt_from_metadata_when_missing(tmp_path):
    """M3：failure.json 缺失时，恢复写回的记录也来自 state 元数据（不是空 id/phase）。"""
    runtime, directory, state = _run_gate_spec(tmp_path)
    (directory / FAILURE_FILE).unlink()
    state["fail"] = False
    save_state(directory, state)

    _resume_gate(runtime, tmp_path)
    failure = load_failure(directory)
    meta = state["failure"]
    assert (failure["id"], failure["phase"], failure["error"]) == (meta["id"], meta["phase"], meta["error"])
    assert failure["recover_count"] == 1


def test_snapshot_failure_marker_unwritable_still_blocks_resume(tmp_path, monkeypatch):
    """M4：失败标记写不进 state 时，不得留下可再次 approve / recover 的成功状态。"""
    from loop_graph_core import session as session_mod

    calls: list[int] = []

    def counting_work(state):
        calls.append(1)
        return {"n": state.get("n", 0) + 1, "status": "awaiting_approval"}

    spec = GraphSpec(
        entry="entry",
        nodes={"entry": entry, "work": counting_work, "finalize": finalize},
        edges={"work": END, "finalize": END},
        conditional_edges={"entry": route_entry},
    )

    def snapshot_sabotage(*args, **kwargs):
        raise OSError("snapshot directory corrupted")

    real_save_state = session_mod.save_state

    def marker_sabotage(directory, state, **kwargs):
        meta = state.get("failure")
        if isinstance(meta, dict) and meta.get("error") == "snapshot_error":
            raise StateTooLargeError("state 体积超上限：拒绝写入")
        return real_save_state(directory, state, **kwargs)

    monkeypatch.setattr(session_mod, "save_snapshot", snapshot_sabotage)
    monkeypatch.setattr(session_mod, "save_state", marker_sabotage)
    with pytest.raises(OSError, match="corrupted"):
        run_thread(
            spec,
            {"thread_id": "t1", "entry_mode": "run"},
            home=tmp_path,
            thread_id="t1",
            clock=CLOCK,
            max_steps=16,
            allowed_keys=ALLOWED,
        )

    # state 仍是成功态（标记写失败），但 failure.json 封条让任何 decision 都拒绝。
    with pytest.raises(ThreadStateError, match="收尾快照失败"):
        resume_thread(spec, "t1", home=tmp_path, clock=CLOCK, decision="approve", max_steps=16, allowed_keys=ALLOWED)
    with pytest.raises(RecoverRefusedError, match="收尾快照失败"):
        resume_thread(spec, "t1", home=tmp_path, clock=CLOCK, decision="recover", max_steps=16, allowed_keys=ALLOWED)
    assert len(calls) == 1  # 业务节点没有重复执行


def test_failure_record_keeps_only_a_safe_summary(tmp_path):
    """M4：failure.json 只记异常摘要（类型 + 位置 + 短摘要），不落完整 prompt；凭据仍脱敏。"""
    from loop_graph_core.session import ERROR_SUMMARY_LIMIT, failure_record

    def boom():
        raise RuntimeError(
            "token sk-0123456789abcdefghijklmn " + "长正文。" * 100 + " SENTINEL-PROMPT"
        )

    try:
        boom()
    except RuntimeError as exc:
        record = failure_record(tmp_path, exc, "work", CLOCK)
    text = record["traceback"]
    assert "SENTINEL-PROMPT" not in text  # 完整 prompt 不落盘
    assert "sk-0123456789abcdefghijklmn" not in text  # 凭据仍脱敏
    assert "***" in text
    assert text.startswith("RuntimeError: ")
    assert "（at " in text  # 保留可定位的最内层位置
    assert len(text) <= ERROR_SUMMARY_LIMIT + 200
