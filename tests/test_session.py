"""会话编排：run / resume / recover / 失败快照 / 冲突 / 自动审批。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from loop_graph_core.clock import FixedClock
from loop_graph_core.graph import END, GraphSpec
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
