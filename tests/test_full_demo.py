"""full_demo 的端到端测试：session（run/resume/inspect/引擎/恢复）、review 循环与 DAG 子命令。

合并自三个旧 demo 测试文件（旧文件删除）：断言语义
不变，只把命令名换成 full_demo 的分组子命令、app_dir 换成统一的 `.full-demo`。
以子进程跑真实 CLI；PYTHONPATH 显式带上仓库的 src 与 examples，
保证无论包是否已安装都能找到 `loop_graph_core` 与 `full_demo`。
"""

from __future__ import annotations

import argparse
import copy
import importlib.util
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from skip_reasons import MISSING_LANGGRAPH, config_missing

from loop_graph_core.graph import HAS_LANGGRAPH
from loop_graph_core.store import (
    list_snapshots,
    load_failure,
    load_history,
    load_state,
    thread_dir,
)

# 防御：仓库内由 conftest 把 src/ 与 examples/ 加入 sys.path，正常情况下可发现；
# 仅在显式隔离环境缺 full_demo 时整体 skip，避免误导性的 16 条导入失败。
if importlib.util.find_spec("full_demo") is None:
    pytest.skip(
        "full_demo 未安装/不可发现：请 pip install -e examples/full_demo，"
        "或在仓库根运行 pytest（tests/conftest.py 会自动加入 src/ 与 examples/）",
        allow_module_level=True,
    )

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ".full-demo"
DAGS_DIR = REPO_ROOT / "examples" / "full_demo" / "dags"
EXAMPLE_SPECS = ("happy_path.json", "fix_path.json")
ENGINES = ["minigraph"] + (["langgraph"] if HAS_LANGGRAPH else [])
#: 双引擎一致性测试必须两个引擎都在场；单引擎环境显式 skip（`pytest -rs` 可见原因）。
requires_langgraph = pytest.mark.skipif(not HAS_LANGGRAPH, reason=MISSING_LANGGRAPH)

THREAD_ID = "demo-1"


def run_cli(*args: str, env_overrides: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """以子进程跑 `python -m full_demo ...`（真实 CLI 路径）。"""
    env = dict(os.environ)
    paths = [str(REPO_ROOT / "src"), str(REPO_ROOT / "examples")]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    # 子进程 stdout 是管道：argparse 的 --help 中文按 locale 编码写出，统一成 UTF-8 才能解码。
    env["PYTHONIOENCODING"] = "utf-8"
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-m", "full_demo", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
        timeout=90,
    )


class _SubscriptionHandler(BaseHTTPRequestHandler):
    """本地订阅 HTTP fake：记录认证头并返回模型列表 / 生成文本。"""

    authorization = "Basic test-only-secret"

    def do_GET(self) -> None:
        assert self.headers.get("Authorization") == self.authorization
        if self.path != "/api/model":
            self.send_error(404)
            return
        payload = [
            {"providerID": "opencode-go", "id": "model-a"},
            {"providerID": "other", "id": "hidden-model"},
        ]
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        assert self.headers.get("Authorization") == self.authorization
        size = int(self.headers["Content-Length"])
        request = json.loads(self.rfile.read(size))
        assert request["model"] == {"providerID": "opencode-go", "id": "model-a", "variant": "fast"}
        body = json.dumps({"data": {"text": "fake subscription response"}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *args: object) -> None:
        return


@pytest.fixture
def subscription_server():
    """启动本地 fake HTTP 服务，测试完毕后关闭线程。"""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _SubscriptionHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        worker.join(timeout=5)
        server.server_close()


def run_demo(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """`python -m full_demo --home HOME ...`。"""
    return run_cli("--home", str(home), *args)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class _SubscriptionBackend:
    """替代真实 CLI 的 OpenCode 登录后端。"""

    name = "opencode"

    def __init__(self, logged_in: bool) -> None:
        from loop_graph_core.provider_login import Integration

        self.items = (
            [Integration("OpenCode Go", "OpenCode Go", "stored", "opencode")]
            if logged_in
            else []
        )

    def list_integrations(self, env):
        return self.items


@pytest.mark.parametrize("logged_in", [True, False])
def test_subscription_status_serializes_backend_status(logged_in):
    """真实状态投影契约可通过 fake backend 覆盖已 / 未登录。"""
    from full_demo.commands.subscription import _status

    status = _status([_SubscriptionBackend(logged_in)])
    assert status.to_dict()["provider"] == "opencode-go"
    assert status.logged_in is logged_in


def test_subscription_live_and_models_use_local_server(subscription_server, tmp_path):
    """live / models CLI e2e 只连接本地 fake server，输出不包含认证头。"""
    fake_cli = tmp_path / "fake-opencode.py"
    fake_cli.write_text(
        "print('Integration       Label       Source')\n"
        "print('OpenCode Go       OpenCode Go                 stored')\n",
        encoding="utf-8",
    )
    env = {
        "LOOP_OPENCODE_SERVER_URL": subscription_server,
        "LOOP_OPENCODE_AUTH": _SubscriptionHandler.authorization,
        "OPENCODE_BIN": f'"{sys.executable}" "{fake_cli}"',
    }
    models = run_cli("subscription", "models", env_overrides=env)
    assert models.returncode == 0, models.stderr
    assert json.loads(models.stdout) == {"provider": "opencode-go", "models": ["model-a"]}
    assert _SubscriptionHandler.authorization not in models.stdout + models.stderr

    live = run_cli(
        "subscription",
        "live",
        "--model",
        "opencode-go/model-a#fast",
        "--prompt",
        "hello",
        env_overrides=env,
    )
    assert live.returncode == 0, live.stderr
    assert json.loads(live.stdout)["text"] == "fake subscription response"
    assert _SubscriptionHandler.authorization not in live.stdout + live.stderr


def test_subscription_commands_report_missing_server_config():
    """缺服务地址或认证时返回可读 exit 1，不泄漏认证值。"""
    proc = run_cli(
        "subscription",
        "models",
        env_overrides={"LOOP_OPENCODE_SERVER_URL": "", "LOOP_OPENCODE_AUTH": ""},
    )
    assert proc.returncode == 1
    assert "opencode service status" in proc.stderr
    assert "Traceback" not in proc.stderr


@pytest.mark.skipif(
    not (os.environ.get("LOOP_OPENCODE_SERVER_URL") and os.environ.get("LOOP_OPENCODE_AUTH")),
    reason=config_missing("未配置真实 OpenCode server（地址 / Authorization）"),
)
def test_subscription_real_models_when_configured():
    """有本地服务配置时执行真实模型列表请求；缺配置时明确 skip。"""
    proc = run_cli("subscription", "models")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["provider"] == "opencode-go"
    assert isinstance(payload["models"], list)


# --- 入口与帮助 ---------------------------------------------------------------


def test_help_lists_subcommand_groups():
    """`--help` 列出已注册组与设计 12 全部计划入口，并标注未实现状态。"""
    proc = run_cli("--help")
    assert proc.returncode == 0, proc.stderr
    for name in (
        "graph",
        "session",
        "dag",
        "review",
        "provider",
        "subscription",
        "tenant",
        "plugin",
        "demo",
    ):
        assert name in proc.stdout
    llm_help = run_cli("llm", "--help").stdout
    assert all(name in llm_help for name in ("mock", "stream", "error", "none"))
    for name in ("store", "agent", "debug", "context", "monitor", "llm", "patch", "artifacts"):
        assert name in proc.stdout
    assert "graph" in proc.stdout
    graph_help = run_cli("graph", "--help").stdout
    assert "run" in graph_help and "parity" in graph_help
    debug_help = run_cli("debug", "--help").stdout
    assert "dap" in debug_help and "cdp" in debug_help and "并发" in debug_help
    store_help = run_cli("store", "--help").stdout
    assert all(name in store_help for name in ("snapshot", "history", "diff", "rollback", "lock", "size"))
    agent_help = run_cli("agent", "--help").stdout
    assert "run" in agent_help
    context_help = run_cli("context", "--help").stdout
    assert all(name in context_help for name in ("search", "snippet", "docs", "escape"))
    assert "迭代 15 已实现" in proc.stdout
    monitor_help = run_cli("monitor", "--help").stdout
    assert all(name in monitor_help for name in ("run", "diff", "judge"))
    monitor_diff_help = run_cli("monitor", "diff", "--help")
    assert monitor_diff_help.returncode == 0
    assert "SNAPSHOT" in monitor_diff_help.stdout
    assert "Traceback" not in monitor_diff_help.stderr
    assert "迭代 14 已实现" in proc.stdout
    for group in ("context", "monitor", "llm", "patch", "artifacts"):
        assert group in proc.stdout
    assert "迭代 15 未实现" not in proc.stdout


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


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_session_gate_bad_file_returns_cli_error_without_traceback(tmp_path, damage):
    """gate.json 缺失或损坏都返回受控运行错误，不泄漏 traceback。"""
    home = tmp_path / "home"
    thread_id = f"gate-bad-{damage}"
    assert run_demo(home, "session", "run", "--thread-id", thread_id, "--fail").returncode == 1
    directory = thread_dir(home, thread_id, app_dir=APP_DIR)
    gate_path = directory / "gate.json"
    if damage == "corrupt":
        gate_path.write_text("{invalid", encoding="utf-8")
    proc = run_demo(home, "session", "gate", thread_id)
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert "无法读取有效 gate.json" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_session_gate_payload_and_project(tmp_path):
    """gate 展示实际 payload、待审内容、recover_phase、reject 计数；project 字段按请求投影。"""
    home = tmp_path / "home"
    thread_id = "session-gate-view"
    assert run_demo(home, "session", "run", "--thread-id", thread_id, "--seed", "42").returncode == 0

    gate_proc = run_demo(home, "session", "gate", thread_id)
    assert gate_proc.returncode == 0, gate_proc.stderr
    gate = json.loads(gate_proc.stdout)
    assert gate["gate"]["decision"] == "none"
    assert gate["gate"]["reason"] == "prototype_package"
    assert gate["pending_content"]["phase"] == "gate"
    assert gate["pending_content"]["work_value"] == 0.639427
    assert gate["recover_phase"] == "work"
    assert gate["reject_count"] == 0

    project_proc = run_demo(
        home, "session", "project", thread_id, "--fields", "thread_id", "status", "work_runs", "gate_rejections"
    )
    assert project_proc.returncode == 0, project_proc.stderr
    assert json.loads(project_proc.stdout) == {
        "thread_id": thread_id,
        "status": "awaiting_approval",
        "work_runs": 1,
        "gate_rejections": 0,
    }


def test_session_auto_approve_is_noninteractive(tmp_path):
    """auto-approve 不读 stdin：stdin 关闭仍自动审批到 done。"""
    home = tmp_path / "home"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "full_demo",
            "--home",
            str(home),
            "session",
            "auto-approve",
            "--thread-id",
            "auto-approve-1",
            "--seed",
            "42",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        input="",
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(REPO_ROOT / "src"), str(REPO_ROOT / "examples"))), "PYTHONIOENCODING": "utf-8"},
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "done"
    assert payload["gate_decision"] == "approved"
    assert payload["auto_approved"] is True
    assert payload["events"] == ["entry", "work", "gate", "entry", "finalize"]


# --- graph：运行、校验、失败快照与 parity --------------------------------------


def test_graph_run_append_reducer_and_gate(tmp_path):
    """graph run：走到 gate，notes 保留初始值并追加 work note（reducer）。"""
    home = tmp_path / "home"
    proc = run_demo(home, "graph", "run", "--thread-id", "graph-normal", "--seed", "42")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "awaiting_approval"
    assert payload["phase"] == "gate"
    assert payload["events"] == ["entry", "work", "gate"]
    assert payload["notes"] == ["seed: start", "work#1=0.639427"]
    assert payload["reducer"] == "notes append-only (last 10)"
    state = load_state(thread_dir(home, "graph-normal", app_dir=APP_DIR))
    assert state["notes"] == payload["notes"]


@pytest.mark.parametrize(
    ("invalid", "message"),
    [
        ("unknown-key", "未知 state 键"),
        ("enum", "非法取值"),
        ("limit", "超上限"),
    ],
)
def test_graph_run_invalid_state_fails_clearly(tmp_path, invalid, message):
    """未知键、枚举和业务列表上限都由框架 state 校验拒绝（events 是引擎键，入口不校验）。"""
    proc = run_demo(
        tmp_path / "home", "graph", "run", "--thread-id", f"invalid-{invalid}", "--invalid", invalid
    )
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert message in proc.stderr


def test_graph_run_fail_exposes_failure_snapshot(tmp_path):
    """graph run --fail：退出码 1，stdout 空，stderr 摘要含 failure.json 与 state 读数。"""
    home = tmp_path / "home"
    proc = run_demo(home, "graph", "run", "--thread-id", "graph-fail", "--seed", "42", "--fail")
    assert proc.returncode == 1
    assert proc.stdout == ""
    diagnostic = json.loads(proc.stderr)
    assert "demo: work 节点故障" in diagnostic["error"]
    assert diagnostic["failure"] == {
        "phase": "work",
        "recoverable": True,
        "error": "node_error",
    }
    assert diagnostic["state"] == {"status": "failed", "phase": "work", "work_runs": None}
    directory = thread_dir(home, "graph-fail", app_dir=APP_DIR)
    assert load_failure(directory)["phase"] == "work"
    assert load_state(directory)["status"] == "failed"


def test_graph_fail_thread_conflict_keeps_original_failure_untouched(tmp_path):
    """同名已有失败线程冲突不能被包装成当前 --fail 的 work 诊断。"""
    home = tmp_path / "home"
    first = run_demo(home, "graph", "run", "--thread-id", "graph-conflict", "--fail")
    assert first.returncode == 1
    directory = thread_dir(home, "graph-conflict", app_dir=APP_DIR)
    old_state = (directory / "state.json").read_bytes()
    old_failure = (directory / "failure.json").read_bytes()
    history_path = directory / "iterations" / "history.json"
    old_history = history_path.read_bytes() if history_path.exists() else None

    conflict = run_demo(home, "graph", "run", "--thread-id", "graph-conflict", "--fail")
    assert conflict.returncode == 1
    assert conflict.stdout == ""
    assert "线程目录已存在且非空" in conflict.stderr
    assert "demo: work 节点故障" not in conflict.stderr
    assert (directory / "state.json").read_bytes() == old_state
    assert (directory / "failure.json").read_bytes() == old_failure
    assert (history_path.read_bytes() if history_path.exists() else None) == old_history

    demo_home = tmp_path / "demo-home"
    demo_thread = thread_dir(demo_home, "demo-graph-fail", app_dir=APP_DIR)
    demo_thread.mkdir(parents=True)
    (demo_thread / "state.json").write_bytes(old_state)
    (demo_thread / "failure.json").write_bytes(old_failure)
    demo_iterations = demo_thread / "iterations"
    demo_iterations.mkdir()
    if old_history is not None:
        (demo_iterations / "history.json").write_bytes(old_history)
    script = run_demo(demo_home, "demo")
    assert script.returncode == 1
    summary = json.loads(script.stdout)
    assert summary["ok"] is False
    assert summary["failed_step"] == "graph run --fail"
    assert "线程目录已存在且非空" in summary["steps"][-1]["error"]


def test_graph_parity_compares_engines_or_reports_skip(tmp_path):
    """parity：两引擎比较相同读数；未安装 LangGraph 时明确 skipped 且 exit 0。"""
    proc = run_demo(tmp_path / "home", "graph", "parity", "--seed", "42")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    if HAS_LANGGRAPH:
        assert payload["status"] == "ok"
        assert payload["equal"] is True
        assert payload["minigraph"] == payload["langgraph"]
        assert payload["minigraph"]["status"] == "awaiting_approval"
        assert payload["minigraph"]["events"] == ["entry", "work", "gate"]
    else:
        assert payload["status"] == "skipped"
        assert "未安装 langgraph" in payload["reason"]
        assert payload["minigraph"]["status"] == "awaiting_approval"
        assert payload["minigraph"]["events"] == ["entry", "work", "gate"]


def test_graph_parity_comparison_branch_is_independent_of_langgraph(monkeypatch, tmp_path, capsys):
    """即使环境没有 LangGraph，也执行相同/不同双引擎比较逻辑并核调用顺序。"""
    from full_demo.commands import graph

    calls = []
    args = argparse.Namespace(home=tmp_path, thread_id=None, seed=73)

    def fake_run(_args, *, home, thread_id, engine):
        calls.append((engine, _args.seed, thread_id, home))
        return {"status": "awaiting_approval", "phase": "gate", "work_value": 0.25, "events": ["entry", "work", "gate"]}

    monkeypatch.setattr(graph, "_run_one", fake_run)
    monkeypatch.setattr(graph, "HAS_LANGGRAPH", True)
    assert graph._cmd_parity(args) == 0
    same = json.loads(capsys.readouterr().out)
    assert same["equal"] is True
    assert [(engine, seed) for engine, seed, _, _ in calls] == [("minigraph", 73), ("langgraph", 73)]

    calls.clear()

    def fake_different(_args, *, home, thread_id, engine):
        calls.append((engine, _args.seed, thread_id, home))
        return {
            "status": "awaiting_approval",
            "phase": "gate",
            "work_value": 0.25,
            "events": ["entry", "work", "gate"] if engine == "minigraph" else ["entry", "work"],
        }

    monkeypatch.setattr(graph, "_run_one", fake_different)
    assert graph._cmd_parity(args) == 1
    different = json.loads(capsys.readouterr().out)
    assert different["status"] == "failed"
    assert different["equal"] is False
    assert [(engine, seed) for engine, seed, _, _ in calls] == [("minigraph", 73), ("langgraph", 73)]

    monkeypatch.setattr(graph, "HAS_LANGGRAPH", False)
    calls.clear()
    assert graph._cmd_parity(args) == 0
    skipped = json.loads(capsys.readouterr().out)
    assert skipped["status"] == "skipped"
    assert [(engine, seed) for engine, seed, _, _ in calls] == [("minigraph", 73)]


# --- agent：工具循环 / 预算 / 截断归档 / 异常继续 -------------------------------


def test_agent_run_calls_two_tools_and_reducer_appends_history(tmp_path):
    """mock LLM 连续调用 echo / add 后收敛；第二次 invoke 通过 reducer 追加历史。"""
    proc = run_demo(tmp_path / "home", "agent", "run")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["final_answer"] == "工具结果已汇总：42"
    assert payload["prior_history_count"] == 2
    assert payload["history_count"] == 4
    assert payload["append_only"] is True
    assert payload["history"][:2] == payload["prior_history"]
    assert payload["history"][2:] == payload["appended_history"]
    assert payload["prior_history"] != payload["appended_history"]
    assert [item["tool"] for item in payload["prior_history"]] == ["echo", "add"]
    assert [item["tool"] for item in payload["appended_history"]] == ["echo", "add"]
    assert payload["prior_history"][0]["arguments"]["text"] == "mock hello round 1"
    assert payload["appended_history"][0]["arguments"]["text"] == "mock hello round 2"
    assert payload["appended_history"][1]["result"] == "42"


def test_agent_budget_exceeded_is_explicit_error(tmp_path):
    """预算超限退出码 1，诊断带 ToolLoopLimitError、最后一步与步数原因。"""
    proc = run_demo(tmp_path / "home", "agent", "run", "--budget-exceeded")
    assert proc.returncode == 1
    assert proc.stdout == ""
    diagnostic = json.loads(proc.stderr)
    assert diagnostic["error_type"] == "ToolLoopLimitError"
    assert diagnostic["last_step"] == 2
    assert "步数上限" in diagnostic["error"]
    assert len(diagnostic["records"]) == 2


def test_agent_long_result_is_truncated_and_archived(tmp_path):
    """长工具输出在 history 中截断，archive 文件保留完整原文。"""
    home = tmp_path / "home"
    proc = run_demo(home, "agent", "run", "--long-result")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    echo = payload["history"][0]
    assert "[truncated" in echo["result"]
    assert len(payload["archive_paths"]) == 1
    archive = Path(payload["archive_paths"][0])
    assert archive.is_file()
    full_text = archive.read_text(encoding="utf-8")
    expected_full = "LONG:" + "完整归档内容。" * 80
    assert full_text == expected_full
    assert echo["result"] == (
        expected_full[:36]
        + f"…[truncated {len(expected_full) - 48} chars]…"
        + expected_full[-12:]
    )


def test_agent_tool_error_is_observation_and_loop_continues(tmp_path):
    """工具异常记入 observation 后继续调用 add 并给出终答。"""
    proc = run_demo(tmp_path / "home", "agent", "run", "--tool-error")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["history"][0]["tool"] == "echo"
    assert payload["history"][0]["error"].startswith("ValueError")
    assert payload["history"][0]["result"] == ""
    assert payload["tool_error_observed"] is True
    assert payload["history"][1]["tool"] == "add"
    assert payload["history"][1]["result"] == "42"
    assert payload["final_answer"] == "工具结果已汇总：42"
    assert payload["history_count"] == 2


# --- debug：fake adapter DAP 会话 ----------------------------------------------


def test_debug_dap_fake_adapter_full_session():
    """内存管道 fake adapter 完成初始化、断点、栈变量、单步及断开。"""
    proc = run_cli("debug", "dap")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "ok"
    assert [item["step"] for item in payload["steps"]] == [
        "initialize",
        "setBreakpoints",
        "configurationDone",
        "stackTrace",
        "scopes",
        "variables",
        "next",
        "stepIn",
        "stepOut",
        "disconnect",
    ]
    assert payload["steps"][0]["capabilities"]["supportsStepIn"] is True
    assert payload["steps"][1]["verified"] is True
    assert payload["steps"][2]["event"] == "stopped"
    assert payload["steps"][3]["frame"] == "main"
    assert payload["steps"][5]["value"] == "42"
    assert all(item["success"] is True for item in payload["steps"][6:])


@pytest.mark.parametrize(
    ("mode", "message", "operation"),
    [
        ("--timeout", "超时", "DAP 请求 'initialize' 的响应"),
        ("--half-frame", "正文中途结束", "DAP 流在消息正文中途结束"),
    ],
)
def test_debug_dap_failure_modes_are_readable(mode: str, message: str, operation: str):
    """无响应与半截帧均返回 DAPError 可读诊断、退出码 1、stdout 为空。"""
    from full_demo.commands.debug import _dap_session

    from loop_graph_core.debug.dap import DAPError

    proc = run_cli("debug", "dap", mode)
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert message in proc.stderr
    assert "DAP" in proc.stderr
    assert operation in proc.stderr
    assert "Traceback" not in proc.stderr
    with pytest.raises(DAPError, match=message):
        _dap_session(timeout_demo=mode == "--timeout", half_frame=mode == "--half-frame")


def test_debug_cdp_fake_transport_id_events_concurrency_and_close():
    """CDP fake transport 验证乱序响应 id、事件取队列、并发串行和幂等有界 close。"""
    proc = run_cli("debug", "cdp")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "ok"
    assert payload["request_id_matched"] is True
    assert set(payload["request_ids"]) == {"Page.enable", "Runtime.enable"}
    assert sorted(payload["request_ids"].values()) == [1, 2]
    assert payload["max_active_exchanges"] == 1
    assert payload["events"] == ["Runtime.consoleAPICalled", "Page.loadEventFired"]
    assert payload["event_queue_empty"] is True
    assert payload["close_bounded"] is True
    assert payload["close_idempotent"] is True


@pytest.mark.parametrize(
    ("mode", "message", "operation"),
    [
        ("--missing-dependency", "[cdp]", "websocket-client"),
        ("--timeout", "超时", "CDP 请求 'Runtime.enable' 的响应"),
    ],
)
def test_debug_cdp_error_modes_are_readable(mode: str, message: str, operation: str):
    """缺可选依赖和 fake 无响应都返回可读 CDPError 并退出码 1。"""
    from full_demo.commands.debug import _cmd_cdp

    proc = run_cli("debug", "cdp", mode)
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert message in proc.stderr
    assert "CDP" in proc.stderr or "websocket-client" in proc.stderr
    assert operation in proc.stderr
    assert "Traceback" not in proc.stderr
    args = argparse.Namespace(missing_dependency=mode == "--missing-dependency", timeout=mode == "--timeout")
    assert _cmd_cdp(args) == 1
    if mode == "--timeout":
        from full_demo.commands.debug import _FakeCDPTransport

        from loop_graph_core.debug.cdp import CDPClient, CDPError

        client = CDPClient(
            "ws://fake.invalid/devtools",
            transport_factory=lambda _url, _timeout: _FakeCDPTransport(timeout_mode=True),
            timeout=0.02,
        )
        with pytest.raises(CDPError, match="Runtime.enable"):
            client.send("Runtime.enable")


def test_cdp_missing_dependency_is_translated_by_framework(monkeypatch):
    """导入边界抛 ImportError 后由框架转换为带 extra 指引的 CDPError。"""
    from loop_graph_core.debug import cdp

    def missing_websocket(name: str, package: str | None = None):
        if name == "websocket":
            raise ImportError("simulated absent optional dependency")
        raise AssertionError(f"unexpected import: {name} ({package})")

    monkeypatch.setattr(cdp.importlib, "import_module", missing_websocket)
    with pytest.raises(cdp.CDPError, match=r'loop-graph-core\[cdp\]') as caught:
        cdp.CDPClient("ws://fake.invalid/devtools").send("Runtime.enable")
    assert "websocket-client" in str(caught.value)


# --- context：多根检索 / 片段 / 文档标题 / 路径逃逸 -----------------------------


def test_context_search_aggregates_multiple_roots(tmp_path):
    """重复 --root 聚合命中，并保留命中来自哪个根的索引。"""
    first, second = tmp_path / "kb-one", tmp_path / "kb-two"
    first.mkdir()
    second.mkdir()
    (first / "one.md").write_text("alpha needle here\n", encoding="utf-8")
    (second / "two.txt").write_text("second needle\n", encoding="utf-8")

    proc = run_cli("context", "search", "needle", "--root", str(first), "--root", str(second))
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["match_count"] == 2
    assert [match["root_index"] for match in payload["matches"]] == [0, 1]
    assert [match["file"] for match in payload["matches"]] == ["one.md", "two.txt"]
    assert "后续接入迭代 15 配置字段" in payload["configuration_note"]


def test_context_snippet_truncation_keeps_target_line_nearby(tmp_path):
    """上下文超预算时收缩周边行，但目标行保持在片段中。"""
    root = tmp_path / "kb"
    root.mkdir()
    target = "THE_TARGET_LINE_MUST_REMAIN"
    (root / "source.txt").write_text(
        "before-" + "x" * 80 + "\n" + target + "\n" + "after-" + "y" * 80 + "\n",
        encoding="utf-8",
    )
    proc = run_cli(
        "context", "snippet", "source.txt", "2", "--root", str(root), "--max-chars", "40"
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["line"] == 2
    assert payload["text"] == target
    assert payload["snippet"] == target
    assert payload["truncated"] is True


def test_context_docs_looks_up_heading_section(tmp_path):
    """DocIndex 按标题索引返回标题正文而不是整份 Markdown。"""
    root = tmp_path / "docs"
    root.mkdir()
    (root / "guide.md").write_text(
        "# Guide\n\nintro text\n\n## Retrieval\n\nindexed paragraph\n\n### Detail\n\nchild paragraph\n\n## Other\n\nexcluded\n",
        encoding="utf-8",
    )
    proc = run_cli("context", "docs", "retrieval", "--root", str(root))
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["section"] == "indexed paragraph\n\n### Detail\n\nchild paragraph"
    assert "excluded" not in payload["section"]


def test_context_escape_structurally_rejects_relative_and_absolute_paths(tmp_path):
    """路径逃逸叶子以结构化拒绝读数成功退出，不读取父目录或绝对路径。"""
    root = tmp_path / "kb"
    root.mkdir()
    proc = run_cli("context", "escape", "--root", str(root))
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "ok"
    assert [entry["result"] for entry in payload["rejected"]] == ["rejected", "rejected"]
    assert [entry["attempt"] for entry in payload["rejected"]] == [
        "parent traversal",
        "absolute path",
    ]


# --- monitor：采样快照 / diff / 阈值判定 ---------------------------------------


@pytest.mark.parametrize(("pattern", "expected_leak"), [("growth", True), ("stable", False)])
def test_monitor_run_uses_fake_clock_and_readable_snapshots(tmp_path, pattern, expected_leak):
    """fake 采样模式确定性判定，并将每个 Snapshot 写成可读 JSON。"""
    home = tmp_path / "home"
    proc = run_cli(
        "--home",
        str(home),
        "monitor",
        "run",
        "--pattern",
        pattern,
        "--samples",
        "4",
        "--interval",
        "0.5",
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["pattern"] == pattern
    assert payload["sample_count"] == 4
    assert payload["verdict"]["leak"] is expected_leak
    assert len(payload["snapshot_paths"]) == 4
    stored = [json.loads(Path(path).read_text(encoding="utf-8")) for path in payload["snapshot_paths"]]
    assert stored == payload["snapshots"]
    assert [snapshot["index"] for snapshot in stored] == [0, 1, 2, 3]


def test_monitor_diff_and_configurable_judge(tmp_path):
    """落盘快照可被 diff 和 judge 命令读回，规则阈值从 CLI 参数注入。"""
    home = tmp_path / "home"
    proc = run_cli(
        "--home",
        str(home),
        "monitor",
        "run",
        "--pattern",
        "growth",
        "--samples",
        "3",
    )
    assert proc.returncode == 0, proc.stderr
    paths = json.loads(proc.stdout)["snapshot_paths"]

    diff = run_cli("monitor", "diff", paths[0], paths[1])
    assert diff.returncode == 0, diff.stderr
    delta = json.loads(diff.stdout)["deltas"][0]
    assert delta == {"metric": "memory", "before": 110.0, "after": 120.0, "delta": 10.0}

    expected = ((9, True), (10, False), (11, False))
    for threshold, expected_leak in expected:
        judged = run_cli("monitor", "judge", "--rule", f"memory:max_growth={threshold}", *paths)
        assert judged.returncode == 0, judged.stderr
        result = json.loads(judged.stdout)
        assert result["rule"] == {"memory": {"max_growth": float(threshold)}}
        assert result["snapshot_count"] == 3
        assert result["verdict"]["leak"] is expected_leak
        if expected_leak:
            assert "memory" in result["verdict"]["reasons"][0]
        else:
            assert result["verdict"]["reasons"] == []


@pytest.mark.parametrize(
    ("option", "value", "diagnostic"),
    [
        ("--samples", "-1", "--samples 必须是正整数"),
        ("--interval", "-1", "--interval 必须是有限的非负数"),
        ("--interval", "nan", "--interval 必须是有限的非负数"),
        ("--interval", "inf", "--interval 必须是有限的非负数"),
    ],
)
def test_monitor_run_rejects_invalid_sampling_configuration(tmp_path, option, value, diagnostic):
    """非法采样次数 / 间隔以 CLI 退出码 1 返回可读错误而无 traceback。"""
    proc = run_cli(
        "--home",
        str(tmp_path / "home"),
        "monitor",
        "run",
        "--pattern",
        "growth",
        option,
        value,
    )
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert diagnostic in proc.stderr
    assert "Traceback" not in proc.stderr


@pytest.mark.parametrize("bad_value", ["not-a-number", True, float("nan"), float("inf")])
def test_monitor_diff_and_judge_reject_invalid_snapshot_metrics(tmp_path, bad_value):
    """diff 与 judge 对非法数值 / bool 指标都返回统一可读 CLI 错误。"""
    path = tmp_path / "invalid.json"
    path.write_text(
        json.dumps({"index": 0, "at": "t0", "metrics": {"memory": bad_value}}, allow_nan=True),
        encoding="utf-8",
    )
    for args in (
        ("monitor", "diff", str(path), str(path)),
        ("monitor", "judge", "--rule", "memory:max_growth=1", str(path)),
    ):
        proc = run_cli(*args)
        assert proc.returncode == 1
        assert proc.stdout == ""
        assert "快照指标 'memory' 必须是有限数值" in proc.stderr
        assert "Traceback" not in proc.stderr


# --- LLM / patch / artifacts：离线协议、补丁往返与产物提交 -----------------------


def test_llm_mock_returns_structured_output():
    """结构化适配器将 MockChatLLM 的预置 JSON 文本还原为对象。"""
    proc = run_cli("llm", "mock")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["provider"] == "mock"
    assert payload["structured"] == {
        "answer": "本地 mock 结构化结果",
        "confidence": 0.95,
    }


def test_llm_none_mode_is_explicitly_disabled_not_mock():
    """LOOP_LLM_PROVIDER=none 被识别：chat/structured 立即失败且不伪装 mock。"""
    proc = run_cli("llm", "none", env_overrides={"LOOP_LLM_PROVIDER": "none"})
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["provider"] == "none"
    assert payload["env"] == "LOOP_LLM_PROVIDER=none"
    assert payload["is_mock"] is False
    assert payload["chat_transport"] == "DisabledChatLLM"
    assert payload["llm_adapter"] == "DisabledLLM"
    assert payload["all_calls_failed"] is True
    assert payload["explicit_disabled"] is True
    assert payload["api_key_configured"] is False
    assert payload["alias_provider"] == "none"
    for name in ("chat_complete", "chat_stream", "structured_complete"):
        assert payload["errors"][name]["type"] == "ProviderNotImplementedError"
        assert "provider 'none'" in payload["errors"][name]["message"]
        assert "显式禁用" in payload["errors"][name]["message"]
        assert "mock" not in payload["errors"][name]["message"].lower()


def test_tenant_demo_shows_two_tenant_isolation(tmp_path):
    """tenant demo：同名线程在两租户路径不同且互不可见，非法租户名被拒绝。"""
    proc = run_demo(tmp_path / "home", "tenant", "demo")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["tenants"] == ["tenant-a", "tenant-b"]
    assert payload["paths_differ"] is True
    assert payload["nested"] is False
    assert payload["isolated_before_write"] is True
    assert payload["same_thread_id"] == "tenant-demo-1"
    assert payload["app_dirs"] == {
        "tenant-a": ".full-demo/tenants/tenant-a",
        "tenant-b": ".full-demo/tenants/tenant-b",
    }
    assert payload["states"]["tenant-a"]["owner"] == "tenant-a"
    assert payload["states"]["tenant-b"]["owner"] == "tenant-b"
    assert Path(payload["thread_dirs"]["tenant-a"]).is_dir()
    assert Path(payload["thread_dirs"]["tenant-b"]).is_dir()
    assert payload["rejected"]["tenant_id"] == "../escape"
    assert payload["rejected"]["error_type"] == "TenantIdError"


def test_plugin_demo_hot_swap_and_disable(tmp_path):
    """plugin demo：v1 构图 → 漂移被 pinned 哈希拒绝 → reload v2 旧图保留 v1 → disable 后新构图 DISABLED。"""
    proc = run_demo(tmp_path / "home", "plugin", "demo")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "ok"
    assert payload["plugin"] == "demo-echo"
    assert payload["node_type"] == "demo_echo"
    assert payload["v1_output"] == "hi:v1"
    # 磁盘 pinned 哈希刷新后、演示 manager 自己 reload 前，新构图仍停在 v1（切换必须由 reload 完成）。
    assert payload["before_reload_output"] == "hi:v1"
    assert payload["after_reload_output"] == "hi:v2"
    assert payload["old_graph_preserved"]["after_reload"] == "hi:v1"
    assert payload["old_graph_preserved"]["after_disable"] == "hi:v1"
    assert payload["reload"]["integrity_gate"] == {
        "error_type": "PluginIntegrityError",
        "code": "INTEGRITY",
    }
    assert payload["reload"]["state"] == "enabled"
    assert payload["disabled"]["status"] == "disabled"
    assert payload["disabled"]["new_compose_error_type"] == "PluginDisabledError"
    assert payload["disabled"]["new_compose_error_code"] == "DISABLED"
    # 自包含：只在临时 home 内写插件与 allowlist，结束后不残留外部依赖。
    assert Path(payload["home"]).is_dir()


def test_plugin_demo_explicit_home_is_reusable(tmp_path):
    """显式 --home 重跑 plugin demo 仍成功（结束时插件已停用，allowlist 不残留）。"""
    home = tmp_path / "home"
    first = run_demo(home, "plugin", "demo")
    second = run_demo(home, "plugin", "demo")
    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout)["after_reload_output"] == "hi:v2"


def test_plugin_generic_demo_end_to_end(tmp_path):
    """plugin generic-demo：loader 注册表 / 双格式同级构图 / allowlist / 安全门禁 / 自定义 loader 读数。"""
    proc = run_demo(tmp_path / "home", "plugin", "generic-demo")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "ok"
    assert set(payload) == {
        "status",
        "home",
        "loaders",
        "python_plugin",
        "declarative_plugin",
        "allowlist",
        "declarative_hot_swap",
        "declarative_security",
        "custom_loader",
    }
    assert payload["home"] == str(tmp_path / "home")
    assert Path(payload["home"]).is_dir()

    loaders = payload["loaders"]
    assert loaders["default_format_ids"] == ["python", "declarative"]
    assert loaders["detect_plugin_format"] == {
        "python_dir": "python",
        "declarative_dir": "declarative",
        "unmarked_dir": "python",
    }
    assert loaders["loader_for_format"] == {"python": "python", "declarative": "declarative"}
    assert loaders["unknown_format"] == {"error_type": "PluginValidationError", "code": "VALIDATION"}
    assert loaders["detect_loader"] == {
        "python_dir": "python",
        "declarative_dir": "declarative",
        "widget_dir": "widget",
    }
    assert loaders["multi_entry_conflict"] == {"error_type": "PluginValidationError", "code": "VALIDATION"}

    assert payload["python_plugin"] == {
        "name": "generic-py",
        "format": "python",
        "node_type": "generic_py_echo",
        "state": "enabled",
        "output": "py:hi",
    }

    decl = payload["declarative_plugin"]
    assert decl == {
        "name": "generic-decl",
        "format": "declarative",
        "entry": "plugin.yaml",
        "kinds": ["template", "prompt", "map", "if"],
        "node_types": ["decl_greeting", "decl_map", "decl_prompt", "decl_verdict"],
        "outputs": {
            "greeting": "hello hi",
            "prompt": "prompt:hello hi",
            "messages": [{"role": "user", "content": "prompt:hello hi"}],
            "echo_text": "hello hi",
            "verdict": "yes",
        },
    }

    assert payload["allowlist"] == {
        "legacy_no_format": {
            "allowlist_entry_had_format": False,
            "applied": ["generic-py"],
            "skipped": [],
            "failures": [],
            "output": "py:hi",
        },
        "explicit_format_mismatch": {"error_type": "PluginValidationError", "code": "VALIDATION"},
    }

    assert payload["declarative_hot_swap"] == {
        "integrity_gate": {"error_type": "PluginIntegrityError", "code": "INTEGRITY"},
        "after_refresh_before_reload_output": "hello hi",
        "after_reload_output": "hello hi v2",
        "old_graph_preserved": {"after_reload": "hello hi"},
    }

    assert payload["declarative_security"] == {
        "duplicate_key": {"error_type": "PluginValidationError", "code": "VALIDATION"},
        "template_file_escape": {"error_type": "PluginPathError", "code": "PATH_ESCAPE"},
        "resource_limit": {
            "error_type": "PluginValidationError",
            "code": "VALIDATION",
            "limit": "DECLARATIVE_MAX_YAML_LINES",
        },
    }

    assert payload["custom_loader"] == {
        "format_id": "widget",
        "detect_loader_selected": "widget",
        "inspect": {
            "name": "generic-widget",
            "format": "widget",
            "node_names": ["generic_widget_echo"],
            "dynamic_validated": True,
        },
        "enable_state": "enabled",
        "output": "widget:hi",
        "integrity_gate": {"error_type": "PluginIntegrityError", "code": "INTEGRITY"},
        "after_refresh_before_reload_output": "widget:hi",
        "after_reload_output": "widget:hi v2",
        "old_graph_preserved": {"after_reload": "widget:hi"},
        "coexists_builtin_python": {"inspect_format": "python", "output": "py:hi"},
        "ambiguity": {"error_type": "PluginValidationError", "code": "VALIDATION"},
        "mixed_builtin_entry": "python",
    }


def test_plugin_generic_demo_explicit_home_is_reusable(tmp_path):
    """显式 --home 重跑 generic-demo 仍成功；场景 allowlist 在 home 子目录内，不污染 <home>/.loop-graph-core。"""
    home = tmp_path / "home"
    first = run_demo(home, "plugin", "generic-demo")
    second = run_demo(home, "plugin", "generic-demo")
    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    a = json.loads(first.stdout)
    b = json.loads(second.stdout)
    assert a["status"] == b["status"] == "ok"
    assert a["declarative_hot_swap"]["after_reload_output"] == "hello hi v2"
    assert b["declarative_hot_swap"]["after_reload_output"] == "hello hi v2"
    assert b["custom_loader"]["after_reload_output"] == "widget:hi v2"
    assert not (home / ".loop-graph-core").exists()


def test_plugin_generic_demo_temp_home_cleaned_without_explicit_home():
    """无 --home 时自建临时 home，命令结束后已清理。"""
    proc = run_cli("plugin", "generic-demo")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "ok"
    assert not Path(payload["home"]).exists()


def test_llm_none_from_env_is_recognized_in_process(monkeypatch):
    """真实环境变量 LOOP_LLM_PROVIDER=none 也走 DisabledChatLLM（不是 mock）。"""
    from full_demo.commands.llm import _cmd_none

    from loop_graph_core.llm import DisabledChatLLM, chat_from_env

    monkeypatch.setenv("LOOP_LLM_PROVIDER", "none")
    assert isinstance(chat_from_env(), DisabledChatLLM)
    assert _cmd_none(argparse.Namespace()) == 0


def test_llm_stream_uses_fake_sse_chunks_without_network():
    """fake SSE 逐块解码，输出文本与 chunks 拼接一致。"""
    proc = run_cli("llm", "stream")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["provider"] == "fake-sse"
    assert payload["chunks"] == ["本地", " fake SSE", " 流式输出"]
    assert payload["text"] == "本地 fake SSE 流式输出"


def test_llm_error_classifies_and_redacts_fake_credential():
    """认证错误被归类为永久错误，假凭据脱敏且原串不出现在 JSON。"""
    proc = run_cli("llm", "error")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["error_type"] == "LLMPermanentError"
    assert payload["redacted"] is True
    assert payload["secret_exposed"] is False
    assert "api_key=***" in payload["error"]


@pytest.mark.parametrize("newline", ["lf", "crlf"])
def test_patch_cli_parses_previews_applies_and_reverts(newline):
    """临时仓库补丁完成 parse、dry-run、apply、revert 并恢复原文。"""
    from full_demo.commands.patch import _demo_patch

    patch_text = _demo_patch(newline)
    header, hunk = patch_text.split("@@ -1 +1 @@\n", maxsplit=1)
    assert "\r" not in header
    assert hunk == ("-before\r\n+after\r\n" if newline == "crlf" else "-before\n+after\n")

    proc = run_cli("patch", "run", "--newline", newline)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["parsed"] == [{"kind": "modify", "old_path": "a/notes.txt", "new_path": "b/notes.txt"}]
    assert payload["targets"] == ["notes.txt"]
    assert payload["preview"] == {"dry_run": True, "files": ["notes.txt"]}
    assert payload["apply"] == {"applied": True, "content": "after\n"}
    assert payload["revert"] == {"applied": False, "restored": True}


def test_patch_cli_fails_if_revert_changes_only_newline_bytes(monkeypatch, capsys):
    """仅换行字节被改动时，补丁演示必须拒绝报告恢复成功。"""
    from full_demo.commands import patch as patch_command

    original_revert = patch_command.revert_patch

    def revert_then_corrupt(repo, **kwargs):
        result = original_revert(repo, **kwargs)
        (Path(repo) / "notes.txt").write_bytes(b"before\n")
        return result

    monkeypatch.setattr(patch_command, "revert_patch", revert_then_corrupt)
    code = patch_command._cmd_run(argparse.Namespace(newline="crlf"))
    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert "未按字节恢复" in captured.err


def test_artifacts_cli_collects_writes_manifest_and_exports(tmp_path):
    """线程产物清单可读回，导出目录含产物和 artifacts.json。"""
    home = tmp_path / "home"
    proc = run_cli("--home", str(home), "artifacts", "demo")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["manifest"] == {
        "data/metrics.json": "data/metrics.json",
        "report.md": "report.md",
    }
    assert json.loads(Path(payload["manifest_path"]).read_text(encoding="utf-8")) == payload["manifest"]
    assert payload["export_contains_manifest"] is True
    expected_manifest = {"data/metrics.json": "data/metrics.json", "report.md": "report.md"}
    source_manifest = json.loads(Path(payload["manifest_path"]).read_text(encoding="utf-8"))
    export_manifest = json.loads(Path(payload["exported_manifest_path"]).read_text(encoding="utf-8"))
    assert source_manifest == payload["manifest"] == payload["exported"] == export_manifest == expected_manifest
    source_dir = Path(payload["thread_dir"])
    export_dir = Path(payload["export_dir"])
    for relative in expected_manifest:
        assert (export_dir / relative).read_bytes() == (source_dir / relative).read_bytes()


# --- store：快照 / diff / rollback / 并发锁 / 体积守卫 --------------------------


def test_store_snapshot_diff_rollback_history(tmp_path):
    """完整生命周期：snapshot → 修改 state → snapshot → diff → rollback → history。"""
    home = tmp_path / "home"
    thread_id = "store-lifecycle"
    assert run_demo(home, "session", "run", "--thread-id", thread_id, "--seed", "42").returncode == 0

    first = run_demo(home, "store", "snapshot", thread_id)
    assert first.returncode == 0, first.stderr
    assert json.loads(first.stdout)["snapshot"] == 2

    changed = run_demo(home, "session", "resume", thread_id, "--reject", "修改快照")
    assert changed.returncode == 0, changed.stderr
    assert json.loads(changed.stdout)["work_runs"] == 2
    second = run_demo(home, "store", "snapshot", thread_id)
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout)["snapshot"] == 4

    diff = run_demo(home, "store", "diff", thread_id, "2", "4")
    assert diff.returncode == 0, diff.stderr
    changes = json.loads(diff.stdout)["changes"]
    assert changes["work_runs"] == {"from": 1, "to": 2}
    assert changes["gate_rejections"] == {"from": 0, "to": 1}

    rollback = run_demo(home, "store", "rollback", thread_id, "2")
    assert rollback.returncode == 0, rollback.stderr
    rolled = json.loads(rollback.stdout)
    assert rolled["verified"] is True
    assert rolled["state"]["work_runs"] == 1
    assert load_state(thread_dir(home, thread_id, app_dir=APP_DIR))["work_runs"] == 1

    history = run_demo(home, "store", "history", thread_id)
    assert history.returncode == 0, history.stderr
    history_payload = json.loads(history.stdout)
    assert history_payload["count"] == 4
    assert [item["n"] for item in history_payload["snapshots"]] == [1, 2, 3, 4]


def test_store_lock_uses_two_processes_without_lost_updates(tmp_path):
    """lock 启动两个进程并发写同一 state，writer 标记均保留。"""
    home = tmp_path / "home"
    thread_id = "store-lock"
    assert run_demo(home, "session", "run", "--thread-id", thread_id).returncode == 0

    for _ in range(2):
        proc = run_demo(home, "store", "lock", thread_id)
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["processes"] == 2
        assert sorted(payload["writers"]) == ["writer-a", "writer-b"]
        assert payload["no_lost_updates"] is True
    state = load_state(thread_dir(home, thread_id, app_dir=APP_DIR))
    assert "writers" not in state
    approved = run_demo(home, "session", "resume", thread_id, "--approve")
    assert approved.returncode == 0, approved.stderr
    assert json.loads(approved.stdout)["status"] == "done"


def test_store_size_guard_rejects_over_256_kb_without_writing(tmp_path):
    """写入超 256 KB state 时捕获明确的 StateTooLargeError，且无 state 文件。"""
    home = tmp_path / "home"
    thread_id = "store-too-large"
    proc = run_demo(home, "store", "size", thread_id)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "expected-error"
    assert payload["error_type"] == "StateTooLargeError"
    assert payload["limit_bytes"] == 256 * 1024
    assert payload["state_written"] is False
    assert not (thread_dir(home, thread_id, app_dir=APP_DIR) / "state.json").exists()

    existing_id = "store-size-existing"
    assert run_demo(home, "session", "run", "--thread-id", existing_id).returncode == 0
    state_path = thread_dir(home, existing_id, app_dir=APP_DIR) / "state.json"
    before = state_path.read_bytes()
    existing = run_demo(home, "store", "size", existing_id)
    assert existing.returncode == 0, existing.stderr
    existing_payload = json.loads(existing.stdout)
    assert existing_payload["state_existed_before"] is True
    assert existing_payload["state_preserved"] is True
    assert state_path.read_bytes() == before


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


def test_dag_metadata_round_trips_through_dict_and_state():
    """metadata 嵌套字段经 to_dict/from_dict 与 DAG state 往返且可读。"""
    proc = run_cli("dag", "metadata")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["round_trip"] is True
    expected = {"owner": "dag-metadata-demo", "labels": ["custom", "inspectable"]}
    assert payload["metadata"]["extension"] == expected
    assert payload["state_dag_metadata"]["extension"] == expected


def test_dag_predicate_registry_extension_runs_custom_named_predicate():
    """新增命名判定注册后可被 DAG when 转移解析并驱动执行。"""
    proc = run_cli("dag", "predicate")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert "has_multiple_items" in payload["registered"]
    assert payload["custom_predicate"] == "has_multiple_items"
    assert payload["judge_verdict"] == "ok"
    assert payload["item_count"] == 2
    assert payload["events"] == ["collect", "judge", "fix", "report"]
    assert payload["report"] == "1 项，fix×1"


@pytest.mark.parametrize(
    ("spec_name", "expected_events", "expected_report"),
    [
        ("happy_path.json", ["collect", "judge", "report"], "1 项，fix×0"),
        ("fix_path.json", ["collect", "judge", "fix", "report"], "1 项，fix×1"),
    ],
)
def test_dag_state_round_trip_and_replay(
    tmp_path: Path, spec_name: str, expected_events: list[str], expected_report: str
):
    """happy / fix 路径的首次执行、落盘状态与反序列化重放三者读数一致。"""
    home = tmp_path / "home"
    thread_id = f"dag-state-replay-{spec_name.removesuffix('.json')}"
    proc = run_demo(
        home,
        "dag",
        "state",
        "--spec",
        str(DAGS_DIR / spec_name),
        "--thread-id",
        thread_id,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["state_round_trip"] is True
    assert payload["events"] == expected_events
    assert payload["first_events"] == payload["persisted_events"] == expected_events
    assert payload["first_report"] == payload["persisted_report"] == payload["report"] == expected_report
    state = load_state(thread_dir(home, thread_id, app_dir=APP_DIR))
    assert state["dag"]["entry"] == "collect"
    assert state["events"] == expected_events
    assert state["report"] == expected_report


@pytest.mark.parametrize("corrupt_key", ["report", "events"])
def test_dag_state_detects_corrupt_persisted_readback(tmp_path: Path, monkeypatch, corrupt_key: str):
    """模拟持久化读回字段损坏，state 命令必须拒绝报告重放成功。"""
    from full_demo.commands import dag

    home = tmp_path / "home"
    original_load_state = dag.load_state

    def corrupted(directory):
        state = original_load_state(directory)
        if corrupt_key == "report":
            state["report"] = "corrupted report"
        else:
            state["events"] = ["collect", "report"]
        return state

    monkeypatch.setattr(dag, "load_state", corrupted)
    args = argparse.Namespace(
        home=home,
        engine=None,
        spec=DAGS_DIR / "happy_path.json",
        thread_id=f"dag-corrupt-{corrupt_key}",
    )
    with pytest.raises(RuntimeError, match="首次执行 / 落盘 / 重放不一致"):
        dag._cmd_state(args)


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("cycle", "必须无环"),
        ("dangling", "指向未知节点"),
        ("unknown-type", "未知节点类型"),
    ],
)
def test_dag_invalid_extension_examples_fail_clearly(kind: str, message: str):
    """环、悬空边、未知节点类型均退出 1，stdout 为空并给出具体原因。"""
    proc = run_cli("dag", "invalid", "--kind", kind)
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert message in proc.stderr

def test_ppt_demo_plugin_task_orchestration(tmp_path):
    """ppt demo：插件编排产出 Markdown 产物，热插拔后旧图保留 v1、新图产出 v2。"""
    proc = run_demo(tmp_path / "home", "ppt", "demo")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "ok"
    assert payload["plugin"] == "ppt-builder"
    assert payload["topic"] == "LoopGraph Plugin PPT"

    v1 = payload["v1"]
    v2 = payload["v2"]
    v1_path = Path(v1["artifact_path"])
    v2_path = Path(v2["artifact_path"])
    assert v1_path.is_file()
    assert v2_path.is_file()
    assert v1["slide_count"] > 0
    assert v2["slide_count"] > 0
    assert v1["theme"] == "blue-v1"
    assert v2["theme"] == "sunset-v2"
    assert v1["theme"] != v2["theme"]
    assert payload["old_graph_preserved"] is True
    assert payload["hotplug_ok"] is True
    assert payload["reload_state"] == "enabled"

    # 产物可读且包含主题标记
    v1_text = v1_path.read_text(encoding="utf-8")
    v2_text = v2_path.read_text(encoding="utf-8")
    assert "# LoopGraph Plugin PPT: Overview" in v1_text
    assert "<!-- theme: blue-v1 -->" in v1_text
    assert "<!-- theme: sunset-v2 -->" in v2_text
    assert v1_text.count("\n---\n") == v1["slide_count"] - 1


# --- demo 总剧本 -------------------------------------------------------------

#: 总剧本的步骤清单（顺序敏感）：与 full_demo.commands.demo.steps() 同步。
#: 总剧本调用清单；每个已实现叶子至少出现一次（有状态工作流可重复调用）。
DEMO_STEPS = [
    "graph engine",
    "graph run",
    "graph run --fail",
    "graph parity",
    "store seed",
    "store snapshot",
    "store mutate",
    "store snapshot updated",
    "store diff",
    "store rollback",
    "store history",
    "store lock",
    "store size",
    "session run",
    "session gate",
    "session project",
    "session resume --approve",
    "session reject seed",
    "session resume --reject",
    "session auto-approve",
    "session inspect",
    "session run --fail",
    "session resume --recover",
    "agent run",
    "agent run --budget-exceeded",
    "agent run --long-result",
    "agent run --tool-error",
    "debug dap",
    "debug dap --timeout",
    "debug dap --half-frame",
    "debug cdp",
    "debug cdp --missing-dependency",
    "debug cdp --timeout",
    "context search",
    "context snippet",
    "context docs",
    "context escape",
    "monitor run --growth",
    "monitor run --stable",
    "monitor diff",
    "monitor judge",
    "llm mock",
    "llm stream",
    "llm error",
    "llm none",
    "patch run",
    "artifacts demo",
    "tenant demo",
    "plugin demo",
    "ppt demo",
    "dag validate happy_path.json",
    "dag validate fix_path.json",
    "dag validate predicate_path.json",
    "dag run happy_path.json",
    "dag run fix_path.json",
    "dag run predicate_path.json",
    "dag inspect",
    "dag metadata",
    "dag predicate",
    "dag state",
    "dag invalid",
    "review run",
    "review resume --approve",
    "review inspect",
    "provider list",
    "provider status opencode-go",
    "provider status opencode",
    "provider require opencode-go",
    "provider require opencode",
    "subscription status",
]


def test_demo_script_covers_all_subcommands(tmp_path):
    """demo 子进程 e2e：ok=true，步骤数与已实现子命令的覆盖清单一致。"""
    proc = run_demo(tmp_path / "home", "demo")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert "failed_step" not in payload
    assert [step["step"] for step in payload["steps"]] == DEMO_STEPS
    assert len(payload["steps"]) == len(DEMO_STEPS) == 70

    readings = {step["step"]: step for step in payload["steps"]}
    assert readings["graph engine"]["engine"] in ("minigraph", "langgraph")
    assert readings["graph run"]["state"] == "awaiting_approval"
    assert readings["graph run"]["events"] == ["entry", "work", "gate"]
    assert readings["graph run"]["notes"] == ["seed: start", "work#1=0.639427"]
    assert readings["graph run --fail"]["state"] == "failed"
    assert readings["graph run --fail"]["failure_phase"] == "work"
    assert readings["graph run --fail"]["recoverable"] is True
    assert readings["graph parity"]["status"] in ("ok", "skipped")
    assert readings["agent run"]["history_count"] == 4
    assert readings["agent run"]["prior_history_count"] == 2
    assert readings["agent run"]["append_only"] is True
    assert readings["agent run"]["final_answer"] == "工具结果已汇总：42"
    assert readings["agent run --budget-exceeded"]["error_type"] == "ToolLoopLimitError"
    assert readings["agent run --budget-exceeded"]["last_step"] == 2
    assert readings["agent run --long-result"]["truncated"] is True
    assert readings["agent run --long-result"]["archive_exists"] is True
    assert readings["agent run --tool-error"]["history_count"] == 2
    assert readings["agent run --tool-error"]["final_answer"] == "工具结果已汇总：42"
    assert readings["debug dap"]["steps"] == [
        "initialize",
        "setBreakpoints",
        "configurationDone",
        "stackTrace",
        "scopes",
        "variables",
        "next",
        "stepIn",
        "stepOut",
        "disconnect",
    ]
    assert readings["debug dap"]["frame"] == "main"
    assert readings["debug dap"]["variable"] == "42"
    assert "DAP 请求 'initialize' 的响应" in readings["debug dap --timeout"]["error"]
    assert "正文中途结束" in readings["debug dap --half-frame"]["error"]
    assert set(readings["debug cdp"]["request_ids"].values()) == {1, 2}
    assert readings["debug cdp"]["max_active_exchanges"] == 1
    assert readings["debug cdp"]["events"] == [
        "Runtime.consoleAPICalled",
        "Page.loadEventFired",
    ]
    assert readings["debug cdp"]["close_bounded"] is True
    assert readings["debug cdp"]["close_idempotent"] is True
    assert "[cdp]" in readings["debug cdp --missing-dependency"]["error"]
    assert "CDP 请求 'Runtime.enable' 的响应" in readings["debug cdp --timeout"]["error"]
    assert readings["context search"]["root_count"] == 2
    assert readings["context search"]["match_count"] > 0
    assert "后续接入迭代 15 配置字段" in readings["context search"]["configuration_note"]
    assert readings["context snippet"]["truncated"] is True
    assert readings["context snippet"]["target_preserved"] is True
    assert readings["context docs"]["contains_json_contract"] is True
    assert readings["context docs"]["section_length"] > 0
    assert readings["context escape"]["rejected"] == ["parent traversal", "absolute path"]
    assert readings["monitor run --growth"]["leak"] is True
    assert readings["monitor run --growth"]["sample_count"] == 4
    assert readings["monitor run --stable"]["leak"] is False
    assert readings["monitor run --stable"]["sample_count"] == 4
    assert readings["monitor diff"]["deltas"][0]["delta"] == 10.0
    assert readings["monitor judge"]["rule"] == {"memory": {"max_growth": 5.0}}
    assert readings["monitor judge"]["verdict"]["leak"] is True
    assert readings["llm mock"]["structured"]["answer"] == "本地 mock 结构化结果"
    assert readings["llm stream"]["chunks"] == ["本地", " fake SSE", " 流式输出"]
    assert readings["llm error"]["error_type"] == "LLMPermanentError"
    assert readings["llm error"]["redacted"] is True
    assert readings["llm error"]["secret_exposed"] is False
    assert readings["llm none"]["provider"] == "none"
    assert readings["llm none"]["is_mock"] is False
    assert readings["llm none"]["chat_transport"] == "DisabledChatLLM"
    assert readings["llm none"]["llm_adapter"] == "DisabledLLM"
    assert readings["llm none"]["structured_error_type"] == "ProviderNotImplementedError"
    assert readings["llm none"]["alias_provider"] == "none"
    assert readings["patch run"]["files"] == ["notes.txt"]
    assert readings["patch run"]["restored"] is True
    assert readings["artifacts demo"]["export_contains_manifest"] is True
    assert set(readings["artifacts demo"]["manifest"]) == {"data/metrics.json", "report.md"}
    assert readings["tenant demo"]["tenants"] == ["tenant-a", "tenant-b"]
    assert readings["tenant demo"]["paths_differ"] is True
    assert readings["tenant demo"]["nested"] is False
    assert readings["tenant demo"]["isolated_before_write"] is True
    assert readings["tenant demo"]["owners"] == {"tenant-a": "tenant-a", "tenant-b": "tenant-b"}
    assert readings["tenant demo"]["rejected_error_type"] == "TenantIdError"
    assert readings["plugin demo"]["plugin"] == "demo-echo"
    assert readings["plugin demo"]["v1_output"] == "hi:v1"
    assert readings["plugin demo"]["before_reload_output"] == "hi:v1"
    assert readings["plugin demo"]["after_reload_output"] == "hi:v2"
    assert readings["plugin demo"]["old_graph_preserved"] == {
        "after_reload": "hi:v1",
        "after_disable": "hi:v1",
    }
    assert readings["plugin demo"]["integrity_gate"] == "INTEGRITY"
    assert readings["plugin demo"]["disabled_error_code"] == "DISABLED"
    assert readings["ppt demo"]["plugin"] == "ppt-builder"
    assert readings["ppt demo"]["topic"] == "LoopGraph Plugin PPT"
    assert readings["ppt demo"]["v1_theme"] == "blue-v1"
    assert readings["ppt demo"]["v2_theme"] == "sunset-v2"
    assert readings["ppt demo"]["slide_count"] > 0
    assert readings["ppt demo"]["old_graph_preserved"] is True
    assert readings["ppt demo"]["hotplug_ok"] is True
    assert readings["ppt demo"]["artifact_exists"] is True
    assert readings["store seed"]["state"] == "awaiting_approval"
    assert readings["store snapshot"]["snapshot"] == 2
    assert readings["store mutate"]["work_runs"] == 2
    assert readings["store snapshot updated"]["snapshot"] == 4
    assert readings["store diff"]["from"] == 2 and readings["store diff"]["to"] == 4
    assert "work_runs" in readings["store diff"]["changed_keys"]
    assert readings["store rollback"]["verified"] is True
    assert readings["store rollback"]["work_runs"] == 1
    assert readings["store history"]["count"] == 4
    assert readings["store history"]["snapshot_numbers"] == [1, 2, 3, 4]
    assert readings["store lock"]["processes"] == 2
    assert readings["store lock"]["writers"] == ["writer-a", "writer-b"]
    assert readings["store lock"]["no_lost_updates"] is True
    assert readings["store size"]["error_type"] == "StateTooLargeError"
    assert readings["store size"]["limit_bytes"] == 256 * 1024
    assert readings["session run"]["state"] == "awaiting_approval"
    assert readings["session gate"]["decision"] == "none"
    assert readings["session gate"]["recover_phase"] == "work"
    assert readings["session gate"]["reject_count"] == 0
    assert readings["session project"]["projected"]["thread_id"] == "demo-session"
    assert readings["session project"]["projected"]["status"] == "awaiting_approval"
    assert set(readings["session project"]["projected"]) == {"thread_id", "status", "phase", "work_runs"}
    assert readings["session resume --approve"]["state"] == "done"
    assert readings["session reject seed"]["state"] == "awaiting_approval"
    assert readings["session resume --reject"]["gate_rejections"] == 1
    assert readings["session resume --reject"]["work_runs"] == 2
    assert readings["session auto-approve"]["state"] == "done"
    assert readings["session auto-approve"]["gate_decision"] == "approved"
    assert readings["session auto-approve"]["auto_approved"] is True
    assert readings["session inspect"]["iterations"] >= 1
    assert readings["session run --fail"]["state"] == "failed"
    assert readings["session run --fail"]["failure_phase"] == "work"
    assert readings["session resume --recover"]["state"] == "awaiting_approval"
    assert readings["session resume --recover"]["work_runs"] == 1
    assert readings["dag run happy_path.json"]["events"] == ["collect", "judge", "report"]
    assert readings["dag run fix_path.json"]["events"] == ["collect", "judge", "fix", "report"]
    assert readings["dag run predicate_path.json"]["events"] == ["collect", "judge", "fix", "report"]
    assert readings["dag inspect"]["verdict"] == "ok"
    assert readings["dag metadata"]["round_trip"] is True
    assert readings["dag metadata"]["extension"]["owner"] == "dag-metadata-demo"
    assert readings["dag predicate"]["custom_predicate"] == "has_multiple_items"
    assert readings["dag predicate"]["judge_verdict"] == "ok"
    assert readings["dag predicate"]["item_count"] == 2
    assert readings["dag predicate"]["events"] == ["collect", "judge", "fix", "report"]
    assert readings["dag state"]["state_round_trip"] is True
    assert readings["dag state"]["events"] == ["collect", "judge", "report"]
    assert readings["dag invalid"]["status"] == "expected-error"
    assert "必须无环" in readings["dag invalid"]["error"]
    assert readings["review run"]["attempts"] == readings["review inspect"]["attempts"] == 2
    assert readings["review inspect"]["state"] == "done"
    assert readings["provider list"]["integrations"] == 4
    assert readings["provider list"]["backends"] == ["acme", "opencode"]
    assert readings["provider status opencode-go"]["logged_in"] is True
    assert readings["provider status opencode"]["logged_in"] is False
    assert readings["subscription status"]["provider"] == "opencode-go"
    assert readings["provider require opencode-go"]["logged_in"] is True
    statuses = {step["step"]: step["status"] for step in payload["steps"]}
    # 预期失败/跳过路径被识别，不会误判成总剧本失败。
    assert [name for name, status in statuses.items() if status not in ("ok", "skipped")] == [
        "graph run --fail",
        "store size",
        "session run --fail",
        "agent run --budget-exceeded",
        "debug dap --timeout",
        "debug dap --half-frame",
        "debug cdp --missing-dependency",
        "debug cdp --timeout",
        "dag invalid",
        "provider require opencode",
    ]
    assert {
        statuses["graph run --fail"],
        statuses["agent run --budget-exceeded"],
        statuses["debug dap --timeout"],
        statuses["debug dap --half-frame"],
        statuses["debug cdp --missing-dependency"],
        statuses["debug cdp --timeout"],
        statuses["store size"],
        statuses["session run --fail"],
        statuses["dag invalid"],
        statuses["provider require opencode"],
    } == {"expected-error"}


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
    assert payload["failed_step"] == "graph run"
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
    "llm": "test_llm_none_mode_is_explicitly_disabled_not_mock",
    "patch": "test_patch_cli_parses_previews_applies_and_reverts",
    "artifacts": "test_artifacts_cli_collects_writes_manifest_and_exports",
    "tenant": "test_tenant_demo_shows_two_tenant_isolation",
    "plugin": "test_plugin_demo_hot_swap_and_disable",
    "ppt": "test_ppt_demo_plugin_task_orchestration",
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
        ("graph", "run"): ("test_graph_run_append_reducer_and_gate", "test_graph_run_fail_exposes_failure_snapshot"),
        ("graph", "parity"): ("test_graph_parity_compares_engines_or_reports_skip",),
        ("agent", "run"): (
            "test_agent_run_calls_two_tools_and_reducer_appends_history",
            "test_agent_budget_exceeded_is_explicit_error",
            "test_agent_long_result_is_truncated_and_archived",
            "test_agent_tool_error_is_observation_and_loop_continues",
        ),
        ("debug", "dap"): (
            "test_debug_dap_fake_adapter_full_session",
            "test_debug_dap_failure_modes_are_readable",
        ),
        ("debug", "cdp"): (
            "test_debug_cdp_fake_transport_id_events_concurrency_and_close",
            "test_debug_cdp_error_modes_are_readable",
        ),
        ("context", "search"): ("test_context_search_aggregates_multiple_roots",),
        ("context", "snippet"): ("test_context_snippet_truncation_keeps_target_line_nearby",),
        ("context", "docs"): ("test_context_docs_looks_up_heading_section",),
        ("context", "escape"): (
            "test_context_escape_structurally_rejects_relative_and_absolute_paths",
        ),
        ("monitor", "run"): ("test_monitor_run_uses_fake_clock_and_readable_snapshots",),
        ("monitor", "diff"): ("test_monitor_diff_and_configurable_judge",),
        ("monitor", "judge"): ("test_monitor_diff_and_configurable_judge",),
        ("llm", "mock"): ("test_llm_mock_returns_structured_output",),
        ("llm", "stream"): ("test_llm_stream_uses_fake_sse_chunks_without_network",),
        ("llm", "error"): ("test_llm_error_classifies_and_redacts_fake_credential",),
        ("llm", "none"): ("test_llm_none_mode_is_explicitly_disabled_not_mock",),
        ("patch", "run"): ("test_patch_cli_parses_previews_applies_and_reverts",),
        ("artifacts", "demo"): ("test_artifacts_cli_collects_writes_manifest_and_exports",),
        ("tenant", "demo"): ("test_tenant_demo_shows_two_tenant_isolation",),
        ("plugin", "demo"): ("test_plugin_demo_hot_swap_and_disable",),
        ("plugin", "generic-demo"): ("test_plugin_generic_demo_end_to_end",),
        ("ppt", "demo"): ("test_ppt_demo_plugin_task_orchestration",),
        ("store", "snapshot"): ("test_store_snapshot_diff_rollback_history",),
        ("store", "history"): ("test_store_snapshot_diff_rollback_history",),
        ("store", "diff"): ("test_store_snapshot_diff_rollback_history",),
        ("store", "rollback"): ("test_store_snapshot_diff_rollback_history",),
        ("store", "lock"): ("test_store_lock_uses_two_processes_without_lost_updates",),
        ("store", "size"): ("test_store_size_guard_rejects_over_256_kb_without_writing",),
        ("session", "run"): ("test_run_stops_at_gate", "test_demo_script_covers_all_subcommands"),
        ("session", "resume"): ("test_approve_then_done_with_snapshot", "test_failure_then_recover"),
        ("session", "inspect"): ("test_approve_then_done_with_snapshot", "test_demo_script_covers_all_subcommands"),
        ("session", "gate"): ("test_session_gate_payload_and_project",),
        ("session", "project"): ("test_session_gate_payload_and_project",),
        ("session", "auto-approve"): ("test_session_auto_approve_is_noninteractive",),
        ("dag", "validate"): ("test_validate_example_specs", "test_validate_predicate_spec_via_cli"),
        ("dag", "run"): ("test_example_phase_sequences_differ", "test_predicate_spec_via_cli"),
        ("dag", "inspect"): ("test_dag_inspect_thread", "test_demo_script_covers_all_subcommands"),
        ("dag", "metadata"): ("test_dag_metadata_round_trips_through_dict_and_state",),
        ("dag", "predicate"): ("test_dag_predicate_registry_extension_runs_custom_named_predicate",),
        ("dag", "state"): ("test_dag_state_round_trip_and_replay",),
        ("dag", "invalid"): ("test_dag_invalid_extension_examples_fail_clearly",),
        ("review", "run"): ("test_review_run_gate_approve", "test_demo_script_covers_all_subcommands"),
        ("review", "resume"): ("test_review_run_gate_approve", "test_review_reject_reruns_and_counts"),
        ("review", "inspect"): ("test_demo_script_covers_all_subcommands",),
        ("provider", "list"): ("test_provider_list_aggregates_fake_backends",),
        ("provider", "status"): ("test_provider_status_normalized_exact_match",),
        ("provider", "require"): ("test_provider_require_logged_in", "test_provider_require_not_logged_in_exits_1"),
        ("subscription", "status"): ("test_subscription_status_serializes_backend_status",),
        ("subscription", "live"): ("test_subscription_live_and_models_use_local_server",),
        ("subscription", "models"): ("test_subscription_live_and_models_use_local_server",),
    }
    called_by_demo = {step.command for step in steps()}
    covered_by_tests = set(test_coverage)
    assert actual == covered_by_tests, f"测试覆盖清单与真实叶子不一致：actual={actual}, tests={covered_by_tests}"
    intentionally_not_in_demo = {
        ("subscription", "live"),
        ("subscription", "models"),
        # generic-demo 为自包含验收演示（临时 home 内自跑），不纳入总剧本 demo 聚合。
        ("plugin", "generic-demo"),
    }
    assert actual - intentionally_not_in_demo == called_by_demo, (
        f"demo 覆盖集合与真实叶子不符：actual={actual}, demo={called_by_demo}"
    )
    for path, test_names in test_coverage.items():
        for test_name in test_names:
            assert callable(globals().get(test_name)), f"{' '.join(path)} 缺少测试：{test_name}"
