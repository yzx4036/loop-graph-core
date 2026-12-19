"""第三下游 review_loop 的端到端测试（脚手架可复用性）。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from loop_graph_core.graph import HAS_LANGGRAPH
from loop_graph_core.store import load_history, load_state, thread_dir

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ".review-loop"


def run_cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "review_loop", "--home", str(home), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_run_gate_approve_uses_custom_app_dir(tmp_path):
    home = tmp_path / "home"
    proc = run_cli(home, "run", "--thread-id", "r1", "--topic", "架构评审")
    assert proc.returncode == 0, proc.stderr
    directory = thread_dir(home, "r1", app_dir=APP_DIR)
    state = load_state(directory)
    assert state["status"] == "awaiting_approval"
    assert state["attempts"] == 2
    assert state["findings"] == ["draft v1", "review: 需要修订", "draft v2", "review: pass"]
    assert load_history(directory)

    assert run_cli(home, "resume", "r1", "--approve").returncode == 0
    assert load_state(directory)["status"] == "done"


def test_reject_reruns_and_counts(tmp_path):
    home = tmp_path / "home"
    assert run_cli(home, "run", "--thread-id", "r1").returncode == 0
    directory = thread_dir(home, "r1", app_dir=APP_DIR)
    before = load_state(directory)["attempts"]
    assert run_cli(home, "resume", "r1", "--reject", "证据不足").returncode == 0
    state = load_state(directory)
    assert state["attempts"] > before
    assert state["gate_note"] == "证据不足"
    assert state["status"] in ("awaiting_approval", "failed")


def test_engine_switch_keeps_results(tmp_path):
    home = tmp_path / "home"
    engines = ["minigraph"] + (["langgraph"] if HAS_LANGGRAPH else [])
    states = {}
    for engine in engines:
        proc = run_cli(home, "--engine", engine, "run", "--thread-id", f"r-{engine}")
        assert proc.returncode == 0, proc.stderr
        states[engine] = load_state(thread_dir(home, f"r-{engine}", app_dir=APP_DIR))
    for engine in engines[1:]:
        assert states[engine]["attempts"] == states["minigraph"]["attempts"]
        assert states[engine]["events"] == states["minigraph"]["events"]

    engine_cmd = run_cli(home, "engine")
    assert engine_cmd.returncode == 0
    assert json.loads(engine_cmd.stdout)["engine"] in ("minigraph", "langgraph")
