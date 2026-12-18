"""store 增强项：体积上限可配、快照元数据可注入、空闲线程目录清理。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from loop_graph_core.clock import FixedClock
from loop_graph_core.store import (
    STATE_FILE,
    StateTooLargeError,
    load_history,
    load_state,
    save_snapshot,
    save_state,
    thread_dir,
    thread_lock,
)

CLOCK = FixedClock(datetime(2026, 12, 18, 3, 0, 0, tzinfo=timezone.utc))


def test_save_state_max_bytes_leaves_old_file(tmp_path):
    directory = tmp_path / "thread"
    save_state(directory, {"ok": 1})
    with pytest.raises(StateTooLargeError):
        save_state(directory, {"payload": "x" * 1000}, max_bytes=64)
    assert load_state(directory) == {"ok": 1}


def test_snapshot_meta_is_injected(tmp_path):
    directory = tmp_path / "thread"
    save_snapshot(directory, {"phase": "review"}, clock=CLOCK, meta={"verdict": "go"})
    entry = load_history(directory)[0]
    assert entry["verdict"] == "go"
    assert entry["phase"] == "review"
    assert entry["n"] == 1
    # meta 不得覆盖框架维护的字段。
    save_snapshot(directory, {"phase": "gate"}, clock=CLOCK, meta={"n": 99, "phase": "bogus"})
    second = load_history(directory)[1]
    assert second["n"] == 2
    assert second["phase"] == "gate"


def test_thread_lock_cleanup_if_unused(tmp_path):
    import os

    directory = tmp_path / "thread"
    with thread_lock(directory, cleanup_if_unused=True):
        assert directory.is_dir()
    if os.name == "nt":
        # Windows：被持有的锁文件无法删除，清理是 best-effort（可留只含 .lock 的目录）。
        assert not directory.exists() or [p.name for p in directory.iterdir()] == [".lock"]
    else:
        assert not directory.exists()


def test_thread_lock_keeps_used_directory(tmp_path):
    directory = tmp_path / "thread"
    save_state(directory, {"ok": 1})
    with thread_lock(directory, cleanup_if_unused=True):
        pass
    assert (directory / STATE_FILE).is_file()


def test_thread_dir_app_dir_parameter(tmp_path):
    directory = thread_dir(tmp_path, "t1", app_dir=".my-app")
    assert directory == tmp_path.resolve() / ".my-app" / "threads" / "t1"


def test_repo_lock_dir_is_per_repository(tmp_path):
    from loop_graph_core.store import repo_lock_dir

    first = repo_lock_dir(tmp_path, tmp_path / "repo-a")
    assert first == repo_lock_dir(tmp_path, tmp_path / "repo-a")
    assert first.name.startswith("repo-")
    assert first != repo_lock_dir(tmp_path, tmp_path / "repo-b")
    assert first.parent.name == "locks"
