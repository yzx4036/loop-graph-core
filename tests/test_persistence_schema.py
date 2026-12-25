"""持久化 schema_version 信封与 v0/v1 兼容矩阵（#71 / 迭代 34）。

覆盖：state / failure / 快照 state / 快照 diff / current / history 的 v1 信封写入、
v0 裸对象（无 `schema_version`）兼容读取、未知或非法版本明确失败、损坏 JSON 失败、
以及读取 v0 不就地改写文件（下一次正常 save 才写 v1）。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from loop_graph_core.clock import FixedClock
from loop_graph_core.store import (
    CURRENT_FILE,
    DIFF_FILE,
    FAILURE_FILE,
    HISTORY_FILE,
    PENDING_FILE,
    SCHEMA_VERSION,
    STATE_FILE,
    StoreError,
    current_snapshot,
    load_failure,
    load_history,
    load_snapshot,
    load_state,
    restore_snapshot,
    save_failure,
    save_snapshot,
    save_state,
)

CLOCK = FixedClock(datetime(2026, 12, 25, 3, 0, 0, tzinfo=timezone.utc))


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def test_schema_version_constant():
    assert SCHEMA_VERSION == 1


# --- state.json ---------------------------------------------------------------


def test_save_state_writes_v1_envelope_and_load_unwraps(tmp_path):
    directory = tmp_path / "thread"
    business = {"status": "running", "phase": "work", "n": 1, "events": ["work"]}
    save_state(directory, business)

    raw = _read_json(directory / STATE_FILE)
    assert raw == {
        "schema_version": 1,
        "kind": "state",
        "payload": business,
    }
    assert load_state(directory) == business


def test_state_roundtrip_preserves_business_dict(tmp_path):
    directory = tmp_path / "thread"
    business = {"thread_id": "t1", "nested": {"a": [1, 2, 3]}, "flag": False, "empty": None}
    save_state(directory, business)
    assert load_state(directory) == business
    save_state(directory, {"nested": {"a": [1, 2, 3]}, "flag": False, "empty": None})
    assert load_state(directory) == {"nested": {"a": [1, 2, 3]}, "flag": False, "empty": None}


def test_v0_bare_state_is_readable_and_not_rewritten(tmp_path):
    directory = tmp_path / "thread"
    directory.mkdir()
    path = directory / STATE_FILE
    v0 = {"status": "done", "n": 2}
    _write_json(path, v0)
    before = path.read_bytes()

    assert load_state(directory) == v0
    assert path.read_bytes() == before  # 读取不就地迁移/回写


def test_state_v1_envelope_with_unknown_kind_rejected(tmp_path):
    directory = tmp_path / "thread"
    directory.mkdir()
    _write_json(
        directory / STATE_FILE,
        {"schema_version": 1, "kind": "failure", "payload": {"n": 1}},
    )
    with pytest.raises(StoreError, match="kind"):
        load_state(directory)


def test_state_v1_envelope_missing_or_bad_payload_rejected(tmp_path):
    directory = tmp_path / "thread"
    directory.mkdir()
    _write_json(directory / STATE_FILE, {"schema_version": 1, "kind": "state"})
    with pytest.raises(StoreError, match="payload"):
        load_state(directory)
    _write_json(
        directory / STATE_FILE,
        {"schema_version": 1, "kind": "state", "payload": [1, 2]},
    )
    with pytest.raises(StoreError, match="顶层必须是对象"):
        load_state(directory)


@pytest.mark.parametrize("version", [999, 2, 0, -1, True, "1", None])
def test_state_unknown_or_invalid_schema_version_rejected(tmp_path, version):
    directory = tmp_path / "thread"
    directory.mkdir()
    path = directory / STATE_FILE
    _write_json(path, {"schema_version": version, "kind": "state", "payload": {"n": 1}})
    before = path.read_bytes()

    with pytest.raises(StoreError, match="schema_version"):
        load_state(directory)
    assert path.read_bytes() == before  # 不静默清空/改写


def test_corrupt_state_json_rejected(tmp_path):
    directory = tmp_path / "thread"
    directory.mkdir()
    path = directory / STATE_FILE
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(StoreError, match="不是合法 JSON"):
        load_state(directory)


# --- failure.json -------------------------------------------------------------


def test_failure_v0_bare_object_readable_then_v1_written(tmp_path):
    directory = tmp_path / "thread"
    directory.mkdir()
    v0 = {"id": 1, "phase": "work", "error": "boom", "recoverable": True, "recover_count": 0}
    _write_json(directory / FAILURE_FILE, v0)
    assert load_failure(directory) == v0

    v1 = {"id": 2, "phase": "gate", "error": "snapshot_error", "recoverable": False, "recover_count": 1}
    save_failure(directory, v1)
    raw = _read_json(directory / FAILURE_FILE)
    assert raw == {"schema_version": 1, "kind": "failure", "payload": v1}
    assert load_failure(directory) == v1


def test_failure_missing_returns_none(tmp_path):
    assert load_failure(tmp_path / "missing") is None


@pytest.mark.parametrize("version", [999, 2, 0, True, "1"])
def test_failure_unknown_or_invalid_schema_version_rejected(tmp_path, version):
    directory = tmp_path / "thread"
    directory.mkdir()
    _write_json(
        directory / FAILURE_FILE,
        {"schema_version": version, "kind": "failure", "payload": {"id": 1}},
    )
    with pytest.raises(StoreError, match="schema_version"):
        load_failure(directory)


def test_corrupt_failure_json_rejected(tmp_path):
    directory = tmp_path / "thread"
    directory.mkdir()
    (directory / FAILURE_FILE).write_text("{broken", encoding="utf-8")
    with pytest.raises(StoreError, match="不是合法 JSON"):
        load_failure(directory)


# --- history.json -------------------------------------------------------------


def test_history_v0_bare_list_readable(tmp_path):
    directory = tmp_path / "thread"
    root = directory / "iterations"
    root.mkdir(parents=True)
    entries = [
        {"n": 1, "phase": "work", "timestamp": "2026-12-25T03:00:00+00:00"},
        {"n": 2, "phase": "gate", "timestamp": "2026-12-25T03:01:00+00:00", "verdict": "go"},
    ]
    path = root / HISTORY_FILE
    _write_json(path, entries)
    before = path.read_bytes()

    assert load_history(directory) == entries
    assert path.read_bytes() == before


def test_history_v1_envelope_written_and_unwrapped(tmp_path):
    directory = tmp_path / "thread"
    save_snapshot(directory, {"status": "running", "phase": "work"}, clock=CLOCK, meta={"verdict": "go"})

    raw = _read_json(directory / "iterations" / HISTORY_FILE)
    assert set(raw) == {"schema_version", "kind", "items"}
    assert raw["schema_version"] == 1
    assert raw["kind"] == "history"
    assert isinstance(raw["items"], list)
    assert raw["items"][0]["n"] == 1
    assert raw["items"][0]["verdict"] == "go"

    entries = load_history(directory)
    assert entries == raw["items"]
    assert entries[0]["n"] == 1


def test_history_empty_when_missing(tmp_path):
    directory = tmp_path / "thread"
    assert load_history(directory) == []


@pytest.mark.parametrize("version", [999, 2, 0, True, "1"])
def test_history_unknown_or_invalid_schema_version_rejected(tmp_path, version):
    directory = tmp_path / "thread"
    root = directory / "iterations"
    root.mkdir(parents=True)
    _write_json(
        root / HISTORY_FILE,
        {"schema_version": version, "kind": "history", "items": []},
    )
    with pytest.raises(StoreError, match="schema_version"):
        load_history(directory)


def test_history_envelope_shape_errors_rejected(tmp_path):
    directory = tmp_path / "thread"
    root = directory / "iterations"
    root.mkdir(parents=True)
    path = root / HISTORY_FILE

    _write_json(path, {"schema_version": 1, "kind": "state", "items": []})
    with pytest.raises(StoreError, match="kind"):
        load_history(directory)

    _write_json(path, {"schema_version": 1, "kind": "history"})
    with pytest.raises(StoreError, match="items"):
        load_history(directory)

    _write_json(path, {"schema_version": 1, "kind": "history", "items": "not-a-list"})
    with pytest.raises(StoreError, match="必须是对象列表"):
        load_history(directory)

    _write_json(path, {"schema_version": 1, "kind": "history", "items": ["not-a-dict"]})
    with pytest.raises(StoreError, match="必须是对象列表"):
        load_history(directory)


def test_corrupt_history_json_rejected(tmp_path):
    directory = tmp_path / "thread"
    root = directory / "iterations"
    root.mkdir(parents=True)
    (root / HISTORY_FILE).write_text("{broken", encoding="utf-8")
    with pytest.raises(StoreError, match="不是合法 JSON"):
        load_history(directory)


# --- current.json -------------------------------------------------------------


def test_current_v0_bare_object_readable(tmp_path):
    directory = tmp_path / "thread"
    root = directory / "iterations"
    root.mkdir(parents=True)
    _write_json(root / CURRENT_FILE, {"n": 3})
    assert current_snapshot(directory) == 3


def test_current_v1_envelope_written(tmp_path):
    directory = tmp_path / "thread"
    save_snapshot(directory, {"status": "running", "phase": "work"}, clock=CLOCK)

    raw = _read_json(directory / "iterations" / CURRENT_FILE)
    assert raw == {"schema_version": 1, "kind": "current", "payload": {"n": 1}}
    assert current_snapshot(directory) == 1


@pytest.mark.parametrize("version", [999, 2, 0, True, "1"])
def test_current_unknown_or_invalid_schema_version_rejected(tmp_path, version):
    directory = tmp_path / "thread"
    root = directory / "iterations"
    root.mkdir(parents=True)
    _write_json(root / CURRENT_FILE, {"schema_version": version, "kind": "current", "payload": {"n": 1}})
    with pytest.raises(StoreError, match="schema_version"):
        current_snapshot(directory)


def test_corrupt_current_json_rejected(tmp_path):
    directory = tmp_path / "thread"
    root = directory / "iterations"
    root.mkdir(parents=True)
    (root / CURRENT_FILE).write_text("{broken", encoding="utf-8")
    with pytest.raises(StoreError, match="不是合法 JSON"):
        current_snapshot(directory)


# --- 快照 state.json / diff.json ----------------------------------------------


def test_snapshot_state_and_diff_v1_envelopes_written(tmp_path):
    directory = tmp_path / "thread"
    state = {"status": "running", "phase": "work", "n": 1}
    save_snapshot(directory, state, clock=CLOCK)

    snapshot_dir = directory / "iterations" / "1"
    state_raw = _read_json(snapshot_dir / STATE_FILE)
    assert state_raw == {"schema_version": 1, "kind": "snapshot_state", "payload": state}
    assert load_snapshot(directory, 1) == state

    diff_raw = _read_json(snapshot_dir / DIFF_FILE)
    assert diff_raw == {
        "schema_version": 1,
        "kind": "snapshot_diff",
        "payload": {
            "status": {"from": None, "to": "running"},
            "phase": {"from": None, "to": "work"},
            "n": {"from": None, "to": 1},
        },
    }


def test_snapshot_v0_bare_state_readable_and_next_snapshot_is_v1(tmp_path):
    directory = tmp_path / "thread"
    snapshot_dir = directory / "iterations" / "1"
    snapshot_dir.mkdir(parents=True)
    v0_state = {"status": "running", "phase": "work"}
    _write_json(snapshot_dir / STATE_FILE, v0_state)
    _write_json(snapshot_dir / DIFF_FILE, {"status": {"from": None, "to": "running"}})

    assert load_snapshot(directory, 1) == v0_state

    assert save_snapshot(directory, {"status": "running", "phase": "gate"}, clock=CLOCK) == 2
    raw2 = _read_json(directory / "iterations" / "2" / STATE_FILE)
    assert raw2["schema_version"] == 1
    assert raw2["kind"] == "snapshot_state"
    diff2 = _read_json(directory / "iterations" / "2" / DIFF_FILE)
    assert diff2["schema_version"] == 1
    assert diff2["kind"] == "snapshot_diff"
    assert diff2["payload"]["phase"] == {"from": "work", "to": "gate"}


@pytest.mark.parametrize("version", [999, 2, 0, True, "1"])
def test_snapshot_unknown_or_invalid_schema_version_rejected(tmp_path, version):
    directory = tmp_path / "thread"
    snapshot_dir = directory / "iterations" / "1"
    snapshot_dir.mkdir(parents=True)
    _write_json(
        snapshot_dir / STATE_FILE,
        {"schema_version": version, "kind": "snapshot_state", "payload": {"status": "running"}},
    )
    with pytest.raises(StoreError, match="schema_version"):
        load_snapshot(directory, 1)


def test_snapshot_v1_envelope_bad_kind_rejected(tmp_path):
    directory = tmp_path / "thread"
    snapshot_dir = directory / "iterations" / "1"
    snapshot_dir.mkdir(parents=True)
    _write_json(
        snapshot_dir / STATE_FILE,
        {"schema_version": 1, "kind": "state", "payload": {"status": "running"}},
    )
    with pytest.raises(StoreError, match="kind"):
        load_snapshot(directory, 1)


def test_corrupt_snapshot_state_json_rejected(tmp_path):
    directory = tmp_path / "thread"
    snapshot_dir = directory / "iterations" / "1"
    snapshot_dir.mkdir(parents=True)
    (snapshot_dir / STATE_FILE).write_text("{broken", encoding="utf-8")
    with pytest.raises(StoreError, match="不是合法 JSON"):
        load_snapshot(directory, 1)

# --- Codex 对抗补强：写入保护 / v0 业务字段兼容 / 编码异常统一 ------------------


def test_v0_state_business_schema_version_key_is_preserved(tmp_path):
    directory = tmp_path / "thread"
    directory.mkdir(parents=True)
    business = {"schema_version": 7, "custom": "value"}
    _write_json(directory / STATE_FILE, business)
    assert load_state(directory) == business
    # 正常 save 才升级为信封，业务字段保持在 payload 内。
    save_state(directory, business)
    raw = _read_json(directory / STATE_FILE)
    assert raw == {"schema_version": 1, "kind": "state", "payload": business}
    assert load_state(directory) == business


def test_v0_state_with_schema_version_and_foreign_kind_is_readable(tmp_path):
    directory = tmp_path / "thread"
    directory.mkdir(parents=True)
    path = directory / STATE_FILE
    business = {"schema_version": 7, "kind": "report", "status": "done"}
    _write_json(path, business)
    before = path.read_bytes()

    assert load_state(directory) == business
    assert path.read_bytes() == before  # 读取不就地迁移/回写

    # 写侧判别同口径：非信封的旧业务对象允许覆盖升级为 v1。
    save_state(directory, {"status": "next"})
    assert _read_json(path) == {"schema_version": 1, "kind": "state", "payload": {"status": "next"}}
    assert load_state(directory) == {"status": "next"}


@pytest.mark.parametrize(
    ("data", "pattern"),
    [
        ({"schema_version": 7, "payload": "x"}, "schema_version"),
        ({"schema_version": 7, "items": [1]}, "schema_version"),
        ({"schema_version": 7, "kind": "report", "payload": {"x": 1}}, "schema_version"),
        ({"schema_version": 7, "kind": "state"}, "schema_version"),
        ({"schema_version": 1, "kind": "state"}, "payload"),
    ],
)
def test_schema_version_with_envelope_markers_is_treated_as_envelope(tmp_path, data, pattern):
    directory = tmp_path / "thread"
    directory.mkdir()
    path = directory / STATE_FILE
    _write_json(path, data)
    before = path.read_bytes()

    with pytest.raises(StoreError, match=pattern):
        load_state(directory)
    assert path.read_bytes() == before  # 拒绝且不改写原文件


@pytest.mark.parametrize("bad_payload", [{}, {"n": 0}, {"n": -1}, {"n": "1"}, {"n": True}])
def test_write_guard_rejects_invalid_current_payload_and_preserves_bytes(tmp_path, bad_payload):
    directory = tmp_path / "thread"
    root = directory / "iterations"
    root.mkdir(parents=True)
    target = root / CURRENT_FILE
    _write_json(target, {"schema_version": 1, "kind": "current", "payload": bad_payload})
    before = target.read_bytes()

    with pytest.raises(StoreError, match="正整数"):
        save_snapshot(directory, {"status": "running", "phase": "work"}, clock=CLOCK)
    assert target.read_bytes() == before


@pytest.mark.parametrize(
    "existing",
    [
        ["not-a-dict"],
        {"schema_version": 1, "kind": "history", "items": [{"n": 1}, 3]},
    ],
)
def test_write_guard_rejects_history_with_non_object_items_and_preserves_bytes(tmp_path, existing):
    from loop_graph_core import store as store_module

    directory = tmp_path / "thread"
    root = directory / "iterations"
    root.mkdir(parents=True)
    target = root / HISTORY_FILE
    _write_json(target, existing)
    before = target.read_bytes()

    with pytest.raises(StoreError, match="必须是对象列表"):
        store_module._save_history(root, [{"n": 1}])
    assert target.read_bytes() == before


def test_snapshot_failure_on_invalid_current_keeps_pending_log_and_bytes(tmp_path):
    directory = tmp_path / "thread"
    root = directory / "iterations"
    root.mkdir(parents=True)
    target = root / CURRENT_FILE
    _write_json(target, {"schema_version": 1, "kind": "current", "payload": {"n": 0}})
    before = target.read_bytes()

    with pytest.raises(StoreError, match="正整数"):
        save_snapshot(directory, {"status": "running", "phase": "work"}, clock=CLOCK)
    assert target.read_bytes() == before
    pending = root / PENDING_FILE
    assert pending.is_file()
    pending_data = _read_json(pending)
    assert pending_data["op"] == "snapshot"
    assert pending_data["n"] == 1


def test_rollback_failure_on_invalid_current_keeps_pending_log_and_bytes(tmp_path):
    directory = tmp_path / "thread"
    save_snapshot(directory, {"status": "running", "phase": "work"}, clock=CLOCK)
    root = directory / "iterations"
    target = root / CURRENT_FILE
    _write_json(target, {"schema_version": 1, "kind": "current", "payload": {}})
    before = target.read_bytes()

    with pytest.raises(StoreError, match="正整数"):
        restore_snapshot(directory, 1)
    assert target.read_bytes() == before
    pending = root / PENDING_FILE
    assert pending.is_file()
    pending_data = _read_json(pending)
    assert pending_data["op"] == "rollback"
    assert pending_data["n"] == 1


@pytest.mark.parametrize("kind", ["state", "failure", "history", "current"])
def test_write_refuses_to_overwrite_unknown_future_version(tmp_path, kind):
    directory = tmp_path / "thread"
    directory.mkdir(parents=True)
    filename = {
        "state": STATE_FILE,
        "failure": FAILURE_FILE,
        "history": HISTORY_FILE,
        "current": CURRENT_FILE,
    }[kind]
    body_key = "items" if kind == "history" else "payload"
    target = (directory / "iterations" / filename) if kind in ("history", "current") else (directory / filename)
    if kind in ("history", "current"):
        target.parent.mkdir(parents=True, exist_ok=True)
    future = {"schema_version": 999, "kind": kind, body_key: [] if kind == "history" else {"n": 1}}
    raw = json.dumps(future, ensure_ascii=False)
    target.write_text(raw, encoding="utf-8")

    if kind == "state":
        with pytest.raises(StoreError, match="schema_version"):
            save_state(directory, {"safe": True})
    elif kind == "failure":
        with pytest.raises(StoreError, match="schema_version"):
            save_failure(directory, {"safe": True})
    elif kind == "history":
        with pytest.raises(StoreError, match="schema_version"):
            save_snapshot(directory, {"status": "done"}, clock=CLOCK)
    else:
        with pytest.raises(StoreError, match="schema_version"):
            save_snapshot(directory, {"status": "done"}, clock=CLOCK)
    assert target.read_text(encoding="utf-8") == raw


@pytest.mark.parametrize("target_path", ["state", "failure", "history", "current", "snapshot_state"])
def test_invalid_utf8_raises_store_error_and_preserves_bytes(tmp_path, target_path):
    directory = tmp_path / "thread"
    directory.mkdir(parents=True)
    if target_path in ("history", "current", "snapshot_state"):
        root = directory / "iterations"
        if target_path == "snapshot_state":
            target = root / "1" / STATE_FILE
        else:
            target = root / {"history": HISTORY_FILE, "current": CURRENT_FILE}[target_path]
    else:
        target = directory / {"state": STATE_FILE, "failure": FAILURE_FILE}[target_path]
    target.parent.mkdir(parents=True, exist_ok=True)
    bad = b"\xff\xfe{invalid"
    target.write_bytes(bad)

    with pytest.raises(StoreError):
        if target_path == "state":
            load_state(directory)
        elif target_path == "failure":
            load_failure(directory)
        elif target_path == "history":
            load_history(directory)
        elif target_path == "current":
            current_snapshot(directory)
        else:
            load_snapshot(directory, 1)
    assert target.read_bytes() == bad
