"""提取件的冒烟测试：store 原子写/锁、minigraph 条件边/自环、validate_state 上限。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from loop_graph_core.clock import FixedClock, seeded_rng
from loop_graph_core.graph import END, GraphSpec, StateValidationError, run_graph, validate_state
from loop_graph_core.store import (
    DEFAULT_APP_DIR,
    DEFAULT_THREAD_PREFIX,
    LockTimeoutError,
    ThreadIdError,
    generated_thread_id_re,
    load_state,
    new_thread_id,
    save_state,
    thread_dir,
    thread_lock,
    threads_root,
    validate_thread_id,
)


def test_store_state_atomic_write(tmp_path):
    """save_state 原子写后 load_state 读回同一内容；目录自动创建。"""
    directory = tmp_path / "thread-x"
    payload = {"status": "running", "events": ["entry"], "中文": "不转义"}
    save_state(directory, payload)
    assert load_state(directory) == payload


def test_store_thread_lock_times_out(tmp_path):
    """同一进程内再次打开锁文件（不同 fd）也会被 flock 拒绝，超时抛 LockTimeoutError。"""
    directory = tmp_path / "thread-lock"
    with thread_lock(directory, timeout_s=0.5):
        try:
            with thread_lock(directory, timeout_s=0.1):
                pass
        except LockTimeoutError:
            pass
        else:
            pytest.fail("同一线程目录的第二次加锁应当超时")


def test_minigraph_conditional_edge_and_self_loop():
    """条件边驱动自环：n 累加到 3 才离开，events 记录每一步。"""

    def bump(state):
        return {"n": state.get("n", 0) + 1}

    def route(state):
        return "loop" if state.get("n", 0) < 3 else END

    spec = GraphSpec(entry="loop", nodes={"loop": bump}, conditional_edges={"loop": route})
    result = run_graph(spec, {"n": 0}, max_steps=10)
    assert result["n"] == 3
    assert result["events"] == ["loop", "loop", "loop"]


def test_thread_dir_app_dir(tmp_path):
    """app_dir 可配置：框架默认 `.loop-graph-core`，下游可传自己的应用目录名。"""
    base = tmp_path.resolve()
    assert DEFAULT_APP_DIR == ".loop-graph-core"
    assert threads_root(tmp_path) == base / ".loop-graph-core" / "threads"
    assert thread_dir(tmp_path, "t1") == base / ".loop-graph-core" / "threads" / "t1"
    assert (
        thread_dir(tmp_path, "t1", app_dir=".game-design-workbench")
        == base / ".game-design-workbench" / "threads" / "t1"
    )


def test_new_thread_id_prefix():
    """生成式 thread_id：默认 loop 前缀、自定义前缀可用、非法前缀拒绝、同 seed 可复现。"""
    clock = FixedClock(datetime(2026, 12, 18, 3, 0, 0, tzinfo=timezone.utc))
    assert DEFAULT_THREAD_PREFIX == "loop"

    default_id = new_thread_id(clock, seeded_rng(42))
    assert default_id.startswith("loop-")
    assert generated_thread_id_re("loop").fullmatch(default_id)
    assert validate_thread_id(default_id) == default_id
    assert default_id == new_thread_id(clock, seeded_rng(42))  # 同 seed 同 clock 可复现

    custom_id = new_thread_id(clock, seeded_rng(42), prefix="design")
    assert custom_id.startswith("design-")
    assert generated_thread_id_re("design").fullmatch(custom_id)

    for bad in ("Design", "bad-prefix", "", "1loop", "a b"):
        with pytest.raises(ThreadIdError):
            new_thread_id(clock, seeded_rng(42), prefix=bad)
        with pytest.raises(ThreadIdError):
            generated_thread_id_re(bad)


def test_validate_state_list_limit():
    """limits 注入后超上限抛 StateValidationError；恰好等于上限通过。"""
    validate_state({"events": ["a", "b"]}, limits={"events": 2})
    with pytest.raises(StateValidationError):
        validate_state({"events": ["a", "b", "c"]}, limits={"events": 2})
