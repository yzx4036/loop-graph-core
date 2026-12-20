"""full_demo 的端到端测试：session（run/resume/inspect/引擎/恢复）、review 循环与 DAG 子命令。

合并自三个旧 demo 测试文件（旧文件删除）：断言语义
不变，只把命令名换成 full_demo 的分组子命令、app_dir 换成统一的 `.full-demo`。
以子进程跑真实 CLI；PYTHONPATH 显式带上仓库的 src 与 examples，
保证无论包是否已安装都能找到 `loop_graph_core` 与 `full_demo`。
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from loop_graph_core.graph import HAS_LANGGRAPH
from loop_graph_core.store import (
    list_snapshots,
    load_failure,
    load_history,
    load_state,
    thread_dir,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ".full-demo"
DAGS_DIR = REPO_ROOT / "examples" / "full_demo" / "dags"
EXAMPLE_SPECS = ("happy_path.json", "fix_path.json")
ENGINES = ["minigraph"] + (["langgraph"] if HAS_LANGGRAPH else [])
#: 双引擎一致性测试必须两个引擎都在场；单引擎环境显式 skip（`pytest -rs` 可见原因）。
requires_langgraph = pytest.mark.skipif(
    not HAS_LANGGRAPH, reason="未安装 langgraph：跳过双引擎一致性比较"
)

THREAD_ID = "demo-1"


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    """以子进程跑 `python -m full_demo ...`（真实 CLI 路径）。"""
    env = dict(os.environ)
    paths = [str(REPO_ROOT / "src"), str(REPO_ROOT / "examples")]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    # 子进程 stdout 是管道：argparse 的 --help 中文按 locale 编码写出，统一成 UTF-8 才能解码。
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-m", "full_demo", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )


def run_demo(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """`python -m full_demo --home HOME ...`。"""
    return run_cli("--home", str(home), *args)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# --- 入口与帮助 ---------------------------------------------------------------


def test_help_lists_subcommand_groups():
    """`--help` 列出已注册组与设计 12 全部计划入口，并标注未实现状态。"""
    proc = run_cli("--help")
    assert proc.returncode == 0, proc.stderr
    for name in ("graph", "session", "dag", "review", "provider", "demo"):
        assert name in proc.stdout
    for name in ("store", "agent", "debug", "context", "monitor", "llm", "patch", "artifacts"):
        assert name in proc.stdout
    assert "graph" in proc.stdout and "运行图规格（迭代 12 未实现）" in run_cli("graph", "--help").stdout
    graph_help = run_cli("graph", "--help").stdout
    assert "parity" in graph_help and "迭代 12 未实现" in graph_help
    debug_help = run_cli("debug", "--help").stdout
    assert "dap" in debug_help and "cdp" in debug_help and "迭代 14 未实现" in debug_help
    assert "迭代 12 未实现" in proc.stdout
    assert "迭代 13 未实现" in proc.stdout
    assert "迭代 14 未实现" in proc.stdout
    assert "迭代 15 未实现" in proc.stdout
    assert "未实现" in proc.stdout


# --- provider：fake 多后端登录状态 --------------------------------------------


def test_provider_list_aggregates_fake_backends():
    """list 聚合两个 fake 后端，顺序即后端顺序（OpenCode 三条 + Acme 一条）。"""
    proc = run_cli("provider", "list")
    assert proc.returncode == 0, proc.stderr
    items = json.loads(proc.stdout)
    assert [(item["backend"], item["integration"], item["source"]) for item in items] == [
        ("opencode", "OpenCode Go", "stored"),
        ("opencode", "DeepSeek", "environment"),
        ("opencode", "Legacy", "oauth"),
        ("acme", "Acme Cloud", "stored"),
    ]


def test_provider_status_opencode_go_exact_shape():
    """`opencode-go` 命中 "OpenCode Go"：完整状态 JSON（stored 算已登录）。"""
    proc = run_cli("provider", "status", "opencode-go")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "provider": "opencode-go",
        "logged_in": True,
        "source": "stored",
        "integration": "OpenCode Go",
        "label": "OpenCode_gmail",
        "backend": "opencode",
        "error": None,
    }


@pytest.mark.parametrize(
    ("name", "normalized", "logged_in", "integration", "source"),
    [
        ("OpenCode_Go", "opencode-go", True, "OpenCode Go", "stored"),
        ("deepseek", "deepseek", True, "DeepSeek", "environment"),
        ("legacy", "legacy", False, "Legacy", "oauth"),
        ("acme cloud", "acme-cloud", True, "Acme Cloud", "stored"),
        # 精确匹配、不是前缀：opencode 不命中 "OpenCode Go"。
        ("opencode", "opencode", False, None, None),
    ],
)
def test_provider_status_normalized_exact_match(name, normalized, logged_in, integration, source):
    proc = run_cli("provider", "status", name)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["provider"] == normalized
    assert payload["logged_in"] is logged_in
    assert payload["integration"] == integration
    assert payload["source"] == source


def test_provider_require_logged_in():
    """已登录：输出状态 JSON、退出码 0。"""
    proc = run_cli("provider", "require", "opencode-go")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["logged_in"] is True


def test_provider_require_not_logged_in_exits_1():
    """未登录：退出码 1、stdout 为空、stderr 含 `opencode auth login` 指引。"""
    proc = run_cli("provider", "require", "opencode")
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert "opencode auth login" in proc.stderr


def test_provider_require_unknown_source_explains():
    """未知来源（oauth）不算登录：错误说明只认 stored / environment。"""
    proc = run_cli("provider", "require", "legacy")
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert "stored / environment" in proc.stderr
    assert "opencode auth login" in proc.stderr


def test_provider_register_backend_extends_defaults(monkeypatch):
    """协议扩展：`register_backend` 注册的后端参与默认聚合。

    内置 OpenCode 后端用不存在的 OPENCODE_BIN 降级（解析失败即抛受控错误，
    不会发子进程），因此只剩注册的 Acme 后端。
    """
    from full_demo.commands.provider import FakeAcmeBackend

    from loop_graph_core import provider_login

    monkeypatch.setattr(provider_login, "_REGISTERED_BACKENDS", [])
    provider_login.register_backend(FakeAcmeBackend())
    env = dict(os.environ, OPENCODE_BIN="definitely-not-installed-opencode-xyz")
    items = provider_login.list_integrations(env)
    assert [(item.integration, item.backend) for item in items] == [("Acme Cloud", "acme")]


# --- session：run → gate → approve / reject → 确定性、引擎切换与 recover ------


def test_run_stops_at_gate(tmp_path):
    """run 停在 gate：退出码 0、awaiting_approval、gate.json decision=none。"""
    home = tmp_path / "home"
    proc = run_demo(home, "session", "run", "--thread-id", THREAD_ID, "--seed", "42")
    assert proc.returncode == 0, proc.stderr
    directory = thread_dir(home, THREAD_ID, app_dir=APP_DIR)
    state = load_state(directory)
    assert state["status"] == "awaiting_approval"
    assert read_json(directory / "gate.json")["decision"] == "none"


def test_approve_then_done_with_snapshot(tmp_path):
    """resume --approve → done，且快照与 history 都已落盘；inspect --history 可读。"""
    home = tmp_path / "home"
    assert run_demo(home, "session", "run", "--thread-id", THREAD_ID, "--seed", "42").returncode == 0
    proc = run_demo(home, "session", "resume", THREAD_ID, "--approve")
    assert proc.returncode == 0, proc.stderr
    directory = thread_dir(home, THREAD_ID, app_dir=APP_DIR)
    assert load_state(directory)["status"] == "done"
    assert list_snapshots(directory)  # 至少一轮快照
    assert load_history(directory)  # history.json 可读且非空

    history = run_demo(home, "session", "inspect", THREAD_ID, "--history")
    assert history.returncode == 0, history.stderr
    assert json.loads(history.stdout)


def test_reject_returns_to_work_and_increments(tmp_path):
    """reject → 回 work（work_runs+1）、gate_rejections+1、再次 awaiting；随后 approve → done。"""
    home = tmp_path / "home"
    assert run_demo(home, "session", "run", "--thread-id", THREAD_ID, "--seed", "7").returncode == 0
    directory = thread_dir(home, THREAD_ID, app_dir=APP_DIR)
    before = load_state(directory)

    proc = run_demo(home, "session", "resume", THREAD_ID, "--reject", "证据不足")
    assert proc.returncode == 0, proc.stderr
    state = load_state(directory)
    assert state["gate_rejections"] == before.get("gate_rejections", 0) + 1
    assert state["work_runs"] == before["work_runs"] + 1
    assert state["status"] == "awaiting_approval"

    assert run_demo(home, "session", "resume", THREAD_ID, "--approve").returncode == 0
    assert load_state(directory)["status"] == "done"


def test_same_seed_twice_is_consistent(tmp_path):
    """同 seed 两次独立 run：RNG 驱动的结果（work_value）一致（时间戳除外）。"""
    home = tmp_path / "home"
    assert run_demo(home, "session", "run", "--thread-id", "demo-a", "--seed", "123").returncode == 0
    assert run_demo(home, "session", "run", "--thread-id", "demo-b", "--seed", "123").returncode == 0
    first = load_state(thread_dir(home, "demo-a", app_dir=APP_DIR))
    second = load_state(thread_dir(home, "demo-b", app_dir=APP_DIR))
    assert first["work_value"] == second["work_value"]
    assert first["work_runs"] == second["work_runs"] == 1

    assert run_demo(home, "session", "run", "--thread-id", "demo-c", "--seed", "124").returncode == 0
    other = load_state(thread_dir(home, "demo-c", app_dir=APP_DIR))
    assert other["work_value"] != first["work_value"]


def test_session_engine_switch_keeps_results(tmp_path):
    """--engine 可切换双引擎：同一 seed 的 work_value 与终态一致。

    零依赖环境（未装 langgraph）只跑 minigraph：不把重依赖变成 CI 红。
    """
    home = tmp_path / "home"
    states = {}
    for engine in ENGINES:
        proc = run_demo(home, "--engine", engine, "session", "run", "--thread-id", f"demo-{engine}", "--seed", "42")
        assert proc.returncode == 0, proc.stderr
        states[engine] = load_state(thread_dir(home, f"demo-{engine}", app_dir=APP_DIR))
    if len(ENGINES) > 1:
        assert states["minigraph"]["work_value"] == states["langgraph"]["work_value"]
        assert states["minigraph"]["status"] == states["langgraph"]["status"] == "awaiting_approval"
        assert states["minigraph"]["events"] == states["langgraph"]["events"]

    engine_cmd = run_demo(home, "graph", "engine")
    assert engine_cmd.returncode == 0
    assert json.loads(engine_cmd.stdout)["engine"] in ("minigraph", "langgraph")


def test_failure_then_recover(tmp_path):
    """run --fail → 运行错误 exit 1 + failure.json 可恢复；resume --recover 回到门禁。"""
    home = tmp_path / "home"
    proc = run_demo(home, "session", "run", "--thread-id", THREAD_ID, "--seed", "1", "--fail")
    assert proc.returncode == 1
    assert proc.stdout == ""
    directory = thread_dir(home, THREAD_ID, app_dir=APP_DIR)
    assert load_state(directory)["status"] == "failed"
    failure = load_failure(directory)
    assert failure["recoverable"] is True
    assert failure["phase"] == "work"

    proc = run_demo(home, "session", "resume", THREAD_ID, "--recover")
    assert proc.returncode == 0, proc.stderr
    state = load_state(directory)
    assert state["status"] == "awaiting_approval"
    assert state["work_runs"] == 1


# --- review：内容评审循环（统一 app_dir） -------------------------------------


def test_review_run_gate_approve(tmp_path):
    """run 停在门禁（attempts=2 才通过），history 落盘；approve → done。"""
    home = tmp_path / "home"
    proc = run_demo(home, "review", "run", "--thread-id", "r1", "--topic", "架构评审")
    assert proc.returncode == 0, proc.stderr
    directory = thread_dir(home, "r1", app_dir=APP_DIR)
    state = load_state(directory)
    assert state["status"] == "awaiting_approval"
    assert state["attempts"] == 2
    assert state["findings"] == ["draft v1", "review: 需要修订", "draft v2", "review: pass"]
    assert load_history(directory)

    assert run_demo(home, "review", "resume", "r1", "--approve").returncode == 0
    assert load_state(directory)["status"] == "done"


def test_review_reject_reruns_and_counts(tmp_path):
    home = tmp_path / "home"
    assert run_demo(home, "review", "run", "--thread-id", "r1").returncode == 0
    directory = thread_dir(home, "r1", app_dir=APP_DIR)
    before = load_state(directory)["attempts"]
    assert run_demo(home, "review", "resume", "r1", "--reject", "证据不足").returncode == 0
    state = load_state(directory)
    assert state["attempts"] > before
    assert state["gate_note"] == "证据不足"
    assert state["status"] in ("awaiting_approval", "failed")


def test_review_engine_switch_keeps_results(tmp_path):
    home = tmp_path / "home"
    states = {}
    for engine in ENGINES:
        proc = run_demo(home, "--engine", engine, "review", "run", "--thread-id", f"r-{engine}")
        assert proc.returncode == 0, proc.stderr
        states[engine] = load_state(thread_dir(home, f"r-{engine}", app_dir=APP_DIR))
    for engine in ENGINES[1:]:
        assert states[engine]["attempts"] == states["minigraph"]["attempts"]
        assert states[engine]["events"] == states["minigraph"]["events"]

    engine_cmd = run_demo(home, "graph", "engine")
    assert engine_cmd.returncode == 0
    assert json.loads(engine_cmd.stdout)["engine"] in ("minigraph", "langgraph")


# --- dag：validate / run / inspect --------------------------------------------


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
    home = tmp_path / "home"
    proc = run_demo(
        home, "dag", "run", "--spec", str(DAGS_DIR / "happy_path.json"), "--thread-id", "dag-state"
    )
    assert proc.returncode == 0, proc.stderr
    state = load_state(thread_dir(home, "dag-state", app_dir=APP_DIR))
    assert state["dag"]["entry"] == "collect"
    assert state["verdict"] == "ok"
    assert state["report"] == "1 项，fix×0"


def test_dag_inspect_thread(tmp_path: Path):
    """dag inspect：投影字段 + history（与 session inspect 同一套线程读取）。"""
    home = tmp_path / "home"
    assert run_demo(
        home, "dag", "run", "--spec", str(DAGS_DIR / "happy_path.json"), "--thread-id", "dag-state"
    ).returncode == 0
    proc = run_demo(home, "dag", "inspect", "dag-state", "--history")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["thread_id"] == "dag-state"
    assert payload["verdict"] == "ok"
    assert payload["report"] == "1 项，fix×0"
    assert payload["iterations"]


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
    from full_demo.commands.dag import DAGS_DIR as DEMO_DAGS_DIR
    from full_demo.commands.dag import (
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

    state = load_state(thread_dir(home, "dag-predicate", app_dir=APP_DIR))
    assert state["dag"]["transitions"][0] == {
        "source": "judge",
        "target": "fix",
        "when": "needs_fix",
    }


# --- demo 总剧本 -------------------------------------------------------------

#: 总剧本的步骤清单（顺序敏感）：与 full_demo.commands.demo.steps() 同步。
#: 21 步覆盖 13 个叶子命令（demo 自身除外），validate/run/status/require 等多次调用。
DEMO_STEPS = [
    "graph engine",
    "session run",
    "session resume --approve",
    "session inspect",
    "session run --fail",
    "session resume --recover",
    "dag validate happy_path.json",
    "dag validate fix_path.json",
    "dag validate predicate_path.json",
    "dag run happy_path.json",
    "dag run fix_path.json",
    "dag run predicate_path.json",
    "dag inspect",
    "review run",
    "review resume --approve",
    "review inspect",
    "provider list",
    "provider status opencode-go",
    "provider status opencode",
    "provider require opencode-go",
    "provider require opencode",
]


def test_demo_script_covers_all_subcommands(tmp_path):
    """demo 子进程 e2e：ok=true，步骤数与已实现子命令的覆盖清单一致。"""
    proc = run_demo(tmp_path / "home", "demo")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert "failed_step" not in payload
    assert [step["step"] for step in payload["steps"]] == DEMO_STEPS
    assert len(payload["steps"]) == len(DEMO_STEPS) == 21

    readings = {step["step"]: step for step in payload["steps"]}
    assert readings["graph engine"]["engine"] in ("minigraph", "langgraph")
    assert readings["session run"]["state"] == "awaiting_approval"
    assert readings["session resume --approve"]["state"] == "done"
    assert readings["session inspect"]["iterations"] >= 1
    assert readings["session run --fail"]["state"] == "failed"
    assert readings["session run --fail"]["failure_phase"] == "work"
    assert readings["session resume --recover"]["state"] == "awaiting_approval"
    assert readings["session resume --recover"]["work_runs"] == 1
    assert readings["dag run happy_path.json"]["events"] == ["collect", "judge", "report"]
    assert readings["dag run fix_path.json"]["events"] == ["collect", "judge", "fix", "report"]
    assert readings["dag run predicate_path.json"]["events"] == ["collect", "judge", "fix", "report"]
    assert readings["dag inspect"]["verdict"] == "ok"
    assert readings["review run"]["attempts"] == readings["review inspect"]["attempts"] == 2
    assert readings["review inspect"]["state"] == "done"
    assert readings["provider list"]["integrations"] == 4
    assert readings["provider list"]["backends"] == ["acme", "opencode"]
    assert readings["provider status opencode-go"]["logged_in"] is True
    assert readings["provider status opencode"]["logged_in"] is False
    assert readings["provider require opencode-go"]["logged_in"] is True
    statuses = {step["step"]: step["status"] for step in payload["steps"]}
    # 两条预期失败路径被捕获，而不是让总剧本失败。
    assert [name for name, status in statuses.items() if status != "ok"] == [
        "session run --fail",
        "provider require opencode",
    ]
    assert {statuses["session run --fail"], statuses["provider require opencode"]} == {"expected-error"}


def test_demo_without_home_uses_fresh_temp_home_each_time():
    """不指定 --home：连续两次总剧本都成功，且各自使用不同临时目录。"""
    first = run_cli("demo")
    second = run_cli("demo")
    assert first.returncode == second.returncode == 0
    first_payload = json.loads(first.stdout)
    second_payload = json.loads(second.stdout)
    assert first_payload["ok"] is second_payload["ok"] is True
    assert first_payload["home"] != second_payload["home"]


def test_demo_explicit_home_preserves_thread_conflict_and_data(tmp_path):
    """显式 home 重跑返回 1；原线程 state/history 不被覆盖。"""
    home = tmp_path / "home"
    first = run_demo(home, "demo")
    assert first.returncode == 0, first.stderr
    directory = thread_dir(home, "demo-session", app_dir=APP_DIR)
    original_state = copy.deepcopy(load_state(directory))
    original_history = copy.deepcopy(load_history(directory))

    second = run_demo(home, "demo")
    assert second.returncode == 1
    payload = json.loads(second.stdout)
    assert payload["ok"] is False
    assert payload["failed_step"] == "session run"
    assert load_state(directory) == original_state
    assert load_history(directory) == original_history


def test_demo_fail_step_rejects_existing_recoverable_failure(tmp_path):
    """预置同名可恢复失败线程：冲突不得当成预期 work 故障并进入 recover。"""
    home = tmp_path / "home"
    created = run_demo(home, "session", "run", "--thread-id", "demo-session-fail", "--seed", "42", "--fail")
    assert created.returncode == 1
    directory = thread_dir(home, "demo-session-fail", app_dir=APP_DIR)
    original_state = copy.deepcopy(load_state(directory))
    original_history = copy.deepcopy(load_history(directory))

    proc = run_demo(home, "demo")
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["failed_step"] == "session run --fail"
    assert load_state(directory) == original_state
    assert load_history(directory) == original_history


def test_demo_expected_error_rejects_other_exit_one():
    """预期错误检查必须拒绝其它退出码 1 诊断（例如线程冲突）。"""
    from full_demo.commands.demo import _expect_error, _Result

    with pytest.raises(RuntimeError, match="诊断不符合预期形态"):
        _expect_error(_Result(code=1, stdout="", payload=None, stderr="线程目录已存在且非空"), hint="demo: work 节点故障")


def test_demo_engine_override_is_reported_and_used(tmp_path, monkeypatch):
    """显式 engine 透传所有步骤且覆盖 LOOP_ENGINE 环境选择。"""
    monkeypatch.setenv("LOOP_ENGINE", "minigraph")
    proc = run_demo(tmp_path / "home", "--engine", "minigraph", "demo")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["engine"] == "minigraph"
    assert payload["ok"] is True
    assert {step["engine"] for step in payload["steps"] if step["step"] == "graph engine"} == {"minigraph"}


# --- 元测试 ------------------------------------------------------------------

#: CLI 每个子命令组 → 本文件里覆盖它的测试（组名 == commands/ 模块名）。
GROUP_COVERAGE = {
    "graph": "test_session_engine_switch_keeps_results",
    "session": "test_run_stops_at_gate",
    "dag": "test_validate_example_specs",
    "review": "test_review_run_gate_approve",
    "provider": "test_provider_list_aggregates_fake_backends",
    "demo": "test_demo_script_covers_all_subcommands",
}


def test_every_cli_leaf_has_test_and_demo_coverage():
    """递归枚举 argparse 可执行叶子，核对测试清单与 demo 实际调用清单。

    临时新增已实现叶子（例如 `graph parity`）但未补测试/剧本时，本测试必须红。
    排除 demo 自身和显式标记 `placeholder=True` 的未实现入口。
    """
    from full_demo.cli import build_parser
    from full_demo.commands.demo import steps

    parser = build_parser()
    tree = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))

    def walk(choices, prefix=()):
        leaves = set()
        for name, child in choices.items():
            path = (*prefix, name)
            child_actions = [
                action for action in child._actions if isinstance(action, argparse._SubParsersAction)
            ]
            nested = child_actions[0].choices if child_actions else None
            if nested:
                leaves |= walk(nested, path)
            elif not child._defaults.get("placeholder", False) and path != ("demo",):
                leaves.add(path)
        return leaves

    actual = walk(tree.choices)
    test_coverage = {
        ("graph", "engine"): ("test_session_engine_switch_keeps_results", "test_demo_script_covers_all_subcommands"),
        ("session", "run"): ("test_run_stops_at_gate", "test_demo_script_covers_all_subcommands"),
        ("session", "resume"): ("test_approve_then_done_with_snapshot", "test_failure_then_recover"),
        ("session", "inspect"): ("test_approve_then_done_with_snapshot", "test_demo_script_covers_all_subcommands"),
        ("dag", "validate"): ("test_validate_example_specs", "test_validate_predicate_spec_via_cli"),
        ("dag", "run"): ("test_example_phase_sequences_differ", "test_predicate_spec_via_cli"),
        ("dag", "inspect"): ("test_dag_inspect_thread", "test_demo_script_covers_all_subcommands"),
        ("review", "run"): ("test_review_run_gate_approve", "test_demo_script_covers_all_subcommands"),
        ("review", "resume"): ("test_review_run_gate_approve", "test_review_reject_reruns_and_counts"),
        ("review", "inspect"): ("test_demo_script_covers_all_subcommands",),
        ("provider", "list"): ("test_provider_list_aggregates_fake_backends",),
        ("provider", "status"): ("test_provider_status_normalized_exact_match",),
        ("provider", "require"): ("test_provider_require_logged_in", "test_provider_require_not_logged_in_exits_1"),
    }
    called_by_demo = {step.command for step in steps()}
    covered_by_tests = set(test_coverage)
    assert actual == covered_by_tests, f"测试覆盖清单与真实叶子不一致：actual={actual}, tests={covered_by_tests}"
    assert actual == called_by_demo, f"demo 剧本未覆盖真实叶子：actual={actual}, demo={called_by_demo}"
    for path, test_names in test_coverage.items():
        for test_name in test_names:
            assert callable(globals().get(test_name)), f"{' '.join(path)} 缺少测试：{test_name}"
