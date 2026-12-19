"""minimal_demo 的端到端测试：run → gate → approve / reject → 确定性、引擎切换与 recover。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from loop_graph_core.store import (
    list_snapshots,
    load_failure,
    load_history,
    load_state,
    thread_dir,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
THREAD_ID = "demo-1"


def run_demo(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """以子进程跑 `python -m minimal_demo --home HOME ...`（真实 CLI 路径）。"""
    return subprocess.run(
        [sys.executable, "-m", "minimal_demo", "--home", str(home), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_run_stops_at_gate(tmp_path):
    """run 停在 gate：退出码 0、awaiting_approval、gate.json decision=none。"""
    home = tmp_path / "home"
    proc = run_demo(home, "run", "--thread-id", THREAD_ID, "--seed", "42")
    assert proc.returncode == 0, proc.stderr
    directory = thread_dir(home, THREAD_ID)
    state = load_state(directory)
    assert state["status"] == "awaiting_approval"
    assert read_json(directory / "gate.json")["decision"] == "none"


def test_approve_then_done_with_snapshot(tmp_path):
    """resume --approve → done，且快照与 history 都已落盘；inspect --history 可读。"""
    home = tmp_path / "home"
    assert run_demo(home, "run", "--thread-id", THREAD_ID, "--seed", "42").returncode == 0
    proc = run_demo(home, "resume", THREAD_ID, "--approve")
    assert proc.returncode == 0, proc.stderr
    directory = thread_dir(home, THREAD_ID)
    assert load_state(directory)["status"] == "done"
    assert list_snapshots(directory)  # 至少一轮快照
    assert load_history(directory)  # history.json 可读且非空

    history = run_demo(home, "inspect", THREAD_ID, "--history")
    assert history.returncode == 0, history.stderr
    assert json.loads(history.stdout)


def test_reject_returns_to_work_and_increments(tmp_path):
    """reject → 回 work（work_runs+1）、gate_rejections+1、再次 awaiting；随后 approve → done。"""
    home = tmp_path / "home"
    assert run_demo(home, "run", "--thread-id", THREAD_ID, "--seed", "7").returncode == 0
    directory = thread_dir(home, THREAD_ID)
    before = load_state(directory)

    proc = run_demo(home, "resume", THREAD_ID, "--reject", "证据不足")
    assert proc.returncode == 0, proc.stderr
    state = load_state(directory)
    assert state["gate_rejections"] == before.get("gate_rejections", 0) + 1
    assert state["work_runs"] == before["work_runs"] + 1
    assert state["status"] == "awaiting_approval"

    assert run_demo(home, "resume", THREAD_ID, "--approve").returncode == 0
    assert load_state(directory)["status"] == "done"


def test_same_seed_twice_is_consistent(tmp_path):
    """同 seed 两次独立 run：RNG 驱动的结果（work_value）一致（时间戳除外）。"""
    home = tmp_path / "home"
    assert run_demo(home, "run", "--thread-id", "demo-a", "--seed", "123").returncode == 0
    assert run_demo(home, "run", "--thread-id", "demo-b", "--seed", "123").returncode == 0
    first = load_state(thread_dir(home, "demo-a"))
    second = load_state(thread_dir(home, "demo-b"))
    assert first["work_value"] == second["work_value"]
    assert first["work_runs"] == second["work_runs"] == 1

    assert run_demo(home, "run", "--thread-id", "demo-c", "--seed", "124").returncode == 0
    other = load_state(thread_dir(home, "demo-c"))
    assert other["work_value"] != first["work_value"]


def test_engine_switch_keeps_results(tmp_path):
    """--engine 可切换双引擎：同一 seed 的 work_value 与终态一致。

    零依赖环境（未装 langgraph）只跑 minigraph：不把重依赖变成 CI 红。
    """
    from loop_graph_core.graph import HAS_LANGGRAPH

    home = tmp_path / "home"
    engines = ["minigraph"] + (["langgraph"] if HAS_LANGGRAPH else [])
    states = {}
    for engine in engines:
        proc = run_demo(home, "--engine", engine, "run", "--thread-id", f"demo-{engine}", "--seed", "42")
        assert proc.returncode == 0, proc.stderr
        states[engine] = load_state(thread_dir(home, f"demo-{engine}"))
    if len(engines) > 1:
        assert states["minigraph"]["work_value"] == states["langgraph"]["work_value"]
        assert states["minigraph"]["status"] == states["langgraph"]["status"] == "awaiting_approval"
        assert states["minigraph"]["events"] == states["langgraph"]["events"]

    engine_cmd = run_demo(home, "engine")
    assert engine_cmd.returncode == 0
    assert json.loads(engine_cmd.stdout)["engine"] in ("minigraph", "langgraph")


def test_failure_then_recover(tmp_path):
    """run --fail → 运行错误 exit 1 + failure.json 可恢复；resume --recover 回到门禁。"""
    home = tmp_path / "home"
    proc = run_demo(home, "run", "--thread-id", THREAD_ID, "--seed", "1", "--fail")
    assert proc.returncode == 1
    assert proc.stdout == ""
    directory = thread_dir(home, THREAD_ID)
    assert load_state(directory)["status"] == "failed"
    failure = load_failure(directory)
    assert failure["recoverable"] is True
    assert failure["phase"] == "work"

    proc = run_demo(home, "resume", THREAD_ID, "--recover")
    assert proc.returncode == 0, proc.stderr
    state = load_state(directory)
    assert state["status"] == "awaiting_approval"
    assert state["work_runs"] == 1
