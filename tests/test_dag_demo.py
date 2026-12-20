"""minimal_demo 的 DAG 子命令端到端测试：validate / run / 阶段序列 / state 落盘。

以子进程跑真实 CLI（与 test_demo_e2e 同口径），PYTHONPATH 显式带上仓库的
src 与 examples，保证无论包是否已安装都能找到 `loop_graph_core` 与 `minimal_demo`。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from loop_graph_core.graph import HAS_LANGGRAPH

REPO_ROOT = Path(__file__).resolve().parents[1]
DAGS_DIR = REPO_ROOT / "examples" / "minimal_demo" / "dags"
EXAMPLE_SPECS = ("happy_path.json", "fix_path.json")
ENGINES = ["minigraph"] + (["langgraph"] if HAS_LANGGRAPH else [])
#: 双引擎一致性测试必须两个引擎都在场；单引擎环境显式 skip（`pytest -rs` 可见原因）。
requires_langgraph = pytest.mark.skipif(
    not HAS_LANGGRAPH, reason="未安装 langgraph：跳过双引擎一致性比较"
)


def run_demo(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """以子进程跑 `python -m minimal_demo --home HOME ...`（真实 CLI 路径）。"""
    env = dict(os.environ)
    paths = [str(REPO_ROOT / "src"), str(REPO_ROOT / "examples")]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    return subprocess.run(
        [sys.executable, "-m", "minimal_demo", "--home", str(home), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )


@pytest.mark.parametrize("name", EXAMPLE_SPECS)
def test_validate_example_specs(tmp_path: Path, name: str):
    """两个示例规格都能通过 validate（含 demo registry 类型检查）。"""
    proc = run_demo(tmp_path / "home", "dag", "validate", "--spec", str(DAGS_DIR / name))
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["valid"] is True
    assert payload["entry"] == "collect"


def test_example_phase_sequences_differ(tmp_path: Path):
    """同一 CLI、同一 registry：两个示例 DAG 的阶段序列不同。"""
    sequences = {}
    for name in EXAMPLE_SPECS:
        thread_id = "dag-" + name.removesuffix(".json").replace("_", "-")
        proc = run_demo(
            tmp_path / "home", "dag", "run", "--spec", str(DAGS_DIR / name), "--thread-id", thread_id
        )
        assert proc.returncode == 0, proc.stderr
        sequences[name] = json.loads(proc.stdout)["events"]
    assert sequences["happy_path.json"] == ["collect", "judge", "report"]
    assert sequences["fix_path.json"] == ["collect", "judge", "fix", "report"]


def test_dag_run_persists_dag_state(tmp_path: Path):
    """dag run 走会话层：state.json 里带规格本身（下游 inspect 直接读 state["dag"]）。"""
    from loop_graph_core.store import load_state, thread_dir

    home = tmp_path / "home"
    proc = run_demo(
        home, "dag", "run", "--spec", str(DAGS_DIR / "happy_path.json"), "--thread-id", "dag-state"
    )
    assert proc.returncode == 0, proc.stderr
    state = load_state(thread_dir(home, "dag-state"))
    assert state["dag"]["entry"] == "collect"
    assert state["verdict"] == "ok"
    assert state["report"] == "1 项，fix×0"


def test_invalid_spec_exits_1_with_empty_stdout(tmp_path: Path):
    """非法规格：退出码 1、stdout 为空、原因写 stderr（CLI 契约）。"""
    bad = tmp_path / "bad.json"
    bad.write_text('{"entry": "ghost", "nodes": []}', encoding="utf-8")
    proc = run_demo(tmp_path / "home", "dag", "validate", "--spec", str(bad))
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert "entry" in proc.stderr


def test_unknown_node_type_exits_1(tmp_path: Path):
    """规格合法但节点类型未注册：validate（带 demo registry）明确报错。"""
    spec = tmp_path / "unknown.json"
    spec.write_text(
        json.dumps({"entry": "p", "nodes": [{"id": "p", "type": "ghost"}]}), encoding="utf-8"
    )
    proc = run_demo(tmp_path / "home", "dag", "validate", "--spec", str(spec))
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert "ghost" in proc.stderr


def test_missing_spec_file_exits_1(tmp_path: Path):
    proc = run_demo(tmp_path / "home", "dag", "validate", "--spec", str(tmp_path / "nope.json"))
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert proc.stderr


@pytest.mark.parametrize("engine", ENGINES)
def test_dag_run_on_engine(tmp_path: Path, engine: str):
    """单引擎功能：--engine 指定后阶段序列正确（未装 langgraph 时只跑 minigraph）。"""
    proc = run_demo(
        tmp_path / "home",
        "--engine",
        engine,
        "dag",
        "run",
        "--spec",
        str(DAGS_DIR / "fix_path.json"),
        "--thread-id",
        f"dag-{engine}",
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["events"] == ["collect", "judge", "fix", "report"]


@requires_langgraph
def test_engine_parity_cli(tmp_path: Path):
    """双引擎一致性：同一 DAG 在两个引擎上的阶段序列一致。"""
    sequences = {}
    for engine in ("minigraph", "langgraph"):
        proc = run_demo(
            tmp_path / "home",
            "--engine",
            engine,
            "dag",
            "run",
            "--spec",
            str(DAGS_DIR / "fix_path.json"),
            "--thread-id",
            f"dag-parity-{engine}",
        )
        assert proc.returncode == 0, proc.stderr
        sequences[engine] = json.loads(proc.stdout)["events"]
    assert sequences["langgraph"] == sequences["minigraph"]


def test_predicate_spec_end_to_end():
    """predicate_path：judge 之后按自定义判定（needs_fix）走 fix，双引擎一致。

    库层端到端（CLI 路径见 `test_predicate_spec_via_cli`）：加载 JSON →
    build_graph(predicates=...) → 引擎执行；缺 registry 时构图期即失败（不是运行期）。
    """
    from minimal_demo.dag_demo import DAGS_DIR as DEMO_DAGS_DIR
    from minimal_demo.dag_demo import (
        PREDICATE_SPEC,
        demo_predicates,
        demo_registry,
        load_dag,
    )

    from loop_graph_core.graph import HAS_LANGGRAPH, DagError, build_graph, compile_graph

    dag = load_dag(DEMO_DAGS_DIR / PREDICATE_SPEC)
    assert dag.metadata["demo"] == "predicate"

    engines = ["minigraph"] + (["langgraph"] if HAS_LANGGRAPH else [])
    for engine in engines:
        graph = build_graph(dag, demo_registry(), predicates=demo_predicates())
        final = compile_graph(graph, max_steps=32, engine=engine).invoke(
            {"items": [], "notes": []}
        )
        assert final["events"] == ["collect", "judge", "fix", "report"]

    with pytest.raises(DagError, match="predicates"):
        build_graph(dag, demo_registry())


def test_validate_predicate_spec_via_cli(tmp_path: Path):
    """CLI 的 dag validate 已注入 demo predicates：predicate_path 通过校验。"""
    proc = run_demo(
        tmp_path / "home", "dag", "validate", "--spec", str(DAGS_DIR / "predicate_path.json")
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["valid"] is True


def test_predicate_spec_via_cli(tmp_path: Path):
    """predicate_path 经 CLI 端到端：judge 之后按 needs_fix 判定走 fix。

    happy 的序列是 collect→judge→report，本规格是 collect→judge→fix→report。
    注意 fix_path 的 events 恰好相同（两者都是 judge→fix→report），
    因此再用落盘规格里的 `when` 转移区分「命名判定」与「equals 值匹配」。
    """
    from loop_graph_core.store import load_state, thread_dir

    home = tmp_path / "home"
    proc = run_demo(
        home,
        "dag",
        "run",
        "--spec",
        str(DAGS_DIR / "predicate_path.json"),
        "--thread-id",
        "dag-predicate",
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["events"] == ["collect", "judge", "fix", "report"]

    state = load_state(thread_dir(home, "dag-predicate"))
    assert state["dag"]["transitions"][0] == {
        "source": "judge",
        "target": "fix",
        "when": "needs_fix",
    }
