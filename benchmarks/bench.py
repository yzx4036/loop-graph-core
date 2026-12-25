"""Micro/macro benchmarks for loop-graph-core (stdlib only).

Usage:
  python benchmarks/bench.py --smoke          # quick smoke (few rounds)
  python benchmarks/bench.py --rounds 200     # microbench rounds
  python benchmarks/bench.py --record benchmarks/baseline.json

Notes:
- Records timings only; no gate threshold (CI may run with --smoke).
- Macrobench (full_demo) runs only when full_demo is importable.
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
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"
EXAMPLES = REPO_ROOT / "examples"
for p in (SRC, EXAMPLES):
    s = str(p)
    if s not in sys.path:
        sys.path.insert(0, s)

from loop_graph_core.graph import GraphSpec, compile_graph  # noqa: E402
from loop_graph_core.graph.dag import DagNode, DagSpec, PredicateRegistry, build_graph  # noqa: E402
from loop_graph_core.graph.dag import NodeRegistry  # noqa: E402
from loop_graph_core.graph.state import merge_state  # noqa: E402
from loop_graph_core.store import load_state, save_state, thread_dir  # noqa: E402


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


def bench_graph_execute(rounds: int) -> dict[str, float]:
    def n1(state):
        return {"n": state.get("n", 0) + 1}

    def n2(state):
        return {"seen": True}

    spec = GraphSpec(
        entry="n1",
        nodes={"n1": n1, "n2": n2},
        edges={"n1": "n2", "n2": "END"},
    )
    graph = compile_graph(spec, max_steps=8)

    def run() -> None:
        graph.invoke({"n": 0})

    return _timeit(run, rounds)


def bench_full_demo_macro() -> dict[str, Any]:
    """Macrobench: run a small full_demo CLI script via subprocess if available."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(SRC), str(EXAMPLES), env.get("PYTHONPATH", "")]).strip(os.pathsep)
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [sys.executable, "-m", "full_demo", "--help"]
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", env=env)
    elapsed = (time.perf_counter() - t0) * 1000.0
    return {
        "command": "python -m full_demo --help",
        "returncode": proc.returncode,
        "elapsed_ms": round(elapsed, 4),
        "available": proc.returncode == 0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="loop-graph-core benchmarks")
    parser.add_argument("--rounds", type=int, default=200)
    parser.add_argument("--smoke", action="store_true", help="quick smoke (rounds=20)")
    parser.add_argument("--record", default=None, help="write JSON result to this path")
    args = parser.parse_args(argv)
    rounds = 20 if args.smoke else max(1, args.rounds)

    result: dict[str, Any] = {
        "schema": 1,
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "rounds": rounds,
        "micro": {
            "graph_execute": bench_graph_execute(rounds),
            "state_merge": bench_merge_state(rounds),
            "store_write_read": bench_store_write_read(rounds),
            "dag_build": bench_dag_build(rounds),
        },
        "macro": {
            "full_demo_help": bench_full_demo_macro(),
        },
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.record:
        out = Path(args.record)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"recorded: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
