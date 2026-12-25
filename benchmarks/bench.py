"""Micro/macro benchmarks for loop-graph-core (stdlib only).

Usage:
  python benchmarks/bench.py --smoke          # quick smoke (few rounds)
  python benchmarks/bench.py --rounds 100 --engine minigraph
  python benchmarks/bench.py --record benchmarks/baseline.json

Notes:
- Records timings only; no gate threshold (CI may run with --smoke).
- Records actual engine, langgraph availability and short git commit for comparability.
- Macrobench (full_demo) runs only when full_demo is importable; failure/timeout is
  reported in the result and exits non-zero unless --ignore-macro-failure.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"
EXAMPLES = REPO_ROOT / "examples"
for p in (SRC, EXAMPLES):
    s = str(p)
    if s not in sys.path:
        sys.path.insert(0, s)

from loop_graph_core.graph import (
    ENGINES,
    HAS_LANGGRAPH,
    GraphSpec,
    compile_graph,
    resolve_engine,
)
from loop_graph_core.graph.dag import DagSpec, NodeRegistry, build_graph
from loop_graph_core.graph.state import merge_state
from loop_graph_core.store import load_state, save_state, thread_dir

#: Macrobench 子进程缺省超时（秒）与输出摘要上限（字符）。
MACRO_TIMEOUT_S = 60.0
OUTPUT_SUMMARY_CHARS = 500


def _git_commit() -> str | None:
    """当前仓库提交短哈希（不可用返回 None），用于 baseline 可比性标注。"""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            check=False,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    commit = proc.stdout.strip()
    return commit if proc.returncode == 0 and commit else None


def _output_summary(value: str | bytes | None, limit: int = OUTPUT_SUMMARY_CHARS) -> str:
    """子进程 stdout/stderr 摘要（有界，避免 baseline 膨胀）。"""
    if value is None:
        return ""
    text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
    text = text.strip()
    if len(text) > limit:
        return text[:limit] + "...[truncated]"
    return text


def _timeit(fn: Callable[[], Any], rounds: int) -> dict[str, float]:
    # warmup
    for _ in range(min(5, max(1, rounds // 10))):
        fn()
    samples: list[float] = []
    for _ in range(rounds):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000.0)
    samples.sort()
    return {
        "rounds": rounds,
        "min_ms": round(samples[0], 4),
        "median_ms": round(statistics.median(samples), 4),
        "mean_ms": round(statistics.mean(samples), 4),
        "p95_ms": round(samples[max(0, int(len(samples) * 0.95) - 1)], 4),
        "max_ms": round(samples[-1], 4),
    }


def bench_merge_state(rounds: int) -> dict[str, float]:
    state = {"items": list(range(200)), "status": "init", "n": 0}
    partial = {"items": list(range(10)), "status": "running", "n": 1}
    reducers = {"items": lambda old, new: (old or []) + (new or [])}

    def run() -> None:
        merge_state(state, partial, reducers=reducers)

    return _timeit(run, rounds)


def bench_store_write_read(rounds: int) -> dict[str, float]:
    payload = {"status": "running", "i": 0, "items": list(range(100)), "nested": {"a": 1, "b": "x" * 50}}
    with tempfile.TemporaryDirectory() as td:
        home = Path(td)
        d = thread_dir(home, "bench-1")

        def run() -> None:
            save_state(d, payload)
            load_state(d)

        return _timeit(run, rounds)


def bench_dag_build(rounds: int) -> dict[str, float]:
    # small deterministic DAG: linear 4 nodes
    dag = DagSpec.from_dict({
        "entry": "plan",
        "nodes": [
            {"id": "plan", "type": "echo", "params": {"k": "plan"}},
            {"id": "work", "type": "echo", "params": {"k": "work"}},
            {"id": "review", "type": "echo", "params": {"k": "review"}},
            {"id": "done", "type": "echo", "params": {"k": "done"}},
        ],
        "edges": [["plan", "work"], ["work", "review"], ["review", "done"]],
    })
    reg = NodeRegistry()
    reg.register("echo", lambda spec: (lambda state: {spec.params["k"]: True}))

    def run() -> None:
        build_graph(dag, reg)

    return _timeit(run, rounds)


def bench_graph_execute(rounds: int, engine: str | None = None) -> dict[str, float]:
    def n1(state):
        return {"n": state.get("n", 0) + 1}

    def n2(state):
        return {"seen": True}

    spec = GraphSpec(
        entry="n1",
        nodes={"n1": n1, "n2": n2},
        edges={"n1": "n2", "n2": "END"},
    )
    graph = compile_graph(spec, max_steps=8, engine=engine)

    def run() -> None:
        graph.invoke({"n": 0})

    return _timeit(run, rounds)


def bench_full_demo_macro(timeout: float = MACRO_TIMEOUT_S) -> dict[str, Any]:
    """Macrobench: run `python -m full_demo --help` via subprocess if available."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(SRC), str(EXAMPLES), env.get("PYTHONPATH", "")]).strip(os.pathsep)
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [sys.executable, "-m", "full_demo", "--help"]
    command = "python -m full_demo --help"
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = (time.perf_counter() - t0) * 1000.0
        return {
            "command": command,
            "returncode": None,
            "elapsed_ms": round(elapsed, 4),
            "available": False,
            "timed_out": True,
            "timeout_s": timeout,
            "stdout": _output_summary(exc.stdout),
            "stderr": _output_summary(exc.stderr),
        }
    except OSError as exc:
        elapsed = (time.perf_counter() - t0) * 1000.0
        return {
            "command": command,
            "returncode": None,
            "elapsed_ms": round(elapsed, 4),
            "available": False,
            "timed_out": False,
            "timeout_s": timeout,
            "stdout": "",
            "stderr": _output_summary(str(exc)),
        }
    elapsed = (time.perf_counter() - t0) * 1000.0
    return {
        "command": command,
        "returncode": proc.returncode,
        "elapsed_ms": round(elapsed, 4),
        "available": proc.returncode == 0,
        "timed_out": False,
        "timeout_s": timeout,
        "stdout": _output_summary(proc.stdout),
        "stderr": _output_summary(proc.stderr),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="loop-graph-core benchmarks")
    parser.add_argument("--rounds", type=int, default=200)
    parser.add_argument("--smoke", action="store_true", help="quick smoke (rounds=20)")
    parser.add_argument("--engine", choices=ENGINES, default=None, help="force execution engine")
    parser.add_argument("--macro-timeout", type=float, default=MACRO_TIMEOUT_S, help="macrobench timeout (seconds)")
    parser.add_argument(
        "--ignore-macro-failure",
        action="store_true",
        help="exit 0 even if a macrobench fails/is unavailable",
    )
    parser.add_argument("--record", default=None, help="write JSON result to this path")
    args = parser.parse_args(argv)
    rounds = 20 if args.smoke else max(1, args.rounds)
    try:
        engine = resolve_engine({"LOOP_ENGINE": args.engine} if args.engine else None)
    except (ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    timeout = max(0.001, args.macro_timeout)

    result: dict[str, Any] = {
        "schema": 1,
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "commit": _git_commit(),
        "engine": engine,
        "langgraph_installed": HAS_LANGGRAPH,
        "rounds": rounds,
        "micro": {
            "graph_execute": bench_graph_execute(rounds, engine=engine),
            "state_merge": bench_merge_state(rounds),
            "store_write_read": bench_store_write_read(rounds),
            "dag_build": bench_dag_build(rounds),
        },
        "macro": {
            "full_demo_help": bench_full_demo_macro(timeout),
        },
    }
    macro_ok = all(bool(item.get("available")) for item in result["macro"].values())
    result["macro_ok"] = macro_ok
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.record:
        out = Path(args.record)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"recorded: {out}")
    if not macro_ok and not args.ignore_macro_failure:
        failed = ", ".join(name for name, item in result["macro"].items() if not item.get("available"))
        print(
            f"macro benchmark failed: {failed} (use --ignore-macro-failure to override)",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
