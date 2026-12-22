"""provider 登录验证模块的测试：表格解析、归一化精确匹配、CLI 失败降级与脱敏。"""

from __future__ import annotations

import builtins
import io
import os
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

import pytest
from skip_reasons import POSIX_ONLY, WINDOWS_ONLY

from loop_graph_core import _process, provider_login
from loop_graph_core.provider_login import (
    STDERR_LIMIT,
    Integration,
    LoginBackendError,
    ProviderLoginError,
    _opencode_command,
    _resolve_executable,
    _stderr_excerpt,
    list_integrations,
    normalize_provider,
    provider_login_status,
    register_backend,
    require_provider_login,
)
from loop_graph_core.redact import redact_secrets


def _table(*rows: str) -> str:
    """拼出 CLI 表格输出（每行一段，含行尾换行）。"""
    return "".join(f"{row}\n" for row in rows)


def _make_cli(
    tmp_path: Path, *, stdout: str = "", stderr: str = "", code: int = 0, sleep: float = 0.0
) -> Path:
    """写一个 fake opencode CLI（Python 脚本），返回脚本路径。"""
    lines = ["import sys"]
    if sleep:
        lines += ["import time", f"time.sleep({sleep!r})"]
    if stdout:
        lines.append(f"sys.stdout.write({stdout!r})")
    if stderr:
        lines.append(f"sys.stderr.write({stderr!r})")
    lines.append(f"sys.exit({code!r})")
    script = tmp_path / "fake-opencode.py"
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return script


def _env(script: Path, **extra: str) -> dict[str, str]:
    """完整环境：真实环境 + 通过 `OPENCODE_BIN` 注入 fake CLI。"""
    env = dict(os.environ)
    env["OPENCODE_BIN"] = f'"{sys.executable}" "{script}"'
    env.update(extra)
    return env


class _StaticBackend:
    """测试用后端：固定返回给定集成。"""

    def __init__(self, name: str, items: Sequence[Integration]) -> None:
        self.name = name
        self.items = list(items)

    def list_integrations(self, env: Mapping[str, str]) -> list[Integration]:
        return list(self.items)


class _FailingBackend:
    """测试用后端：探测时抛出给定异常。"""

    def __init__(self, name: str, exc: BaseException) -> None:
        self.name = name
        self.exc = exc

    def list_integrations(self, env: Mapping[str, str]) -> list[Integration]:
        raise self.exc


class _NoopBackend:
    """替代内置后端：不发子进程。"""

    name = "opencode"

    def list_integrations(self, env: Mapping[str, str]) -> list[Integration]:
        return []


def test_normalize_provider():
    assert normalize_provider("OpenCode Go") == "opencode-go"
    assert normalize_provider("  OpenCode_Go ") == "opencode-go"
    assert normalize_provider("opencode.go") == "opencode-go"
    assert normalize_provider("a -  b") == "a-b"
    assert normalize_provider("opencode") == "opencode"


def test_parse_table_fields(tmp_path):
    script = _make_cli(
        tmp_path,
        stdout=_table(
            "OpenCode Go       OpenCode_gmail            stored",
            "MiniMax           minimax                   environment",
        ),
    )
    items = list_integrations(_env(script))
    assert items == [
        Integration(integration="OpenCode Go", label="OpenCode_gmail", source="stored", backend="opencode"),
        Integration(integration="MiniMax", label="minimax", source="environment", backend="opencode"),
    ]
    assert items[0].normalized == "opencode-go"
    assert items[0].to_dict() == {
        "integration": "OpenCode Go",
        "label": "OpenCode_gmail",
        "source": "stored",
        "backend": "opencode",
    }


def test_parse_skips_header_and_blank_lines(tmp_path):
    script = _make_cli(
        tmp_path,
        stdout="\nIntegration       Label       Source\nOpenCode Go       OpenCode Go                 stored\n",
    )
    assert [item.integration for item in list_integrations(_env(script))] == ["OpenCode Go"]


def test_backend_appends_auth_list_subcommand(tmp_path):
    """内置后端必须在 OPENCODE_BIN 之后追加 `auth list`：裸 `opencode` 会进 TUI。"""
    argv_file = tmp_path / "argv.txt"
    script = tmp_path / "fake-opencode.py"
    script.write_text(
        "import sys\n"
        f"open({str(argv_file)!r}, 'w', encoding='utf-8').write(' '.join(sys.argv[1:]))\n"
        "sys.stdout.write('Foo               Foo                         stored\\n')\n",
        encoding="utf-8",
    )
    items = list_integrations(_env(script))
    assert argv_file.read_text(encoding="utf-8") == "auth list"
    assert [item.integration for item in items] == ["Foo"]


def test_duplicate_provider_prefers_stored(tmp_path):
    script = _make_cli(
        tmp_path,
        stdout=_table(
            "DeepSeek          DeepSeek                    environment",
            "DeepSeek          DeepSeek                    stored",
        ),
    )
    status = provider_login_status("deepseek", _env(script))
    assert status.logged_in is True
    assert status.source == "stored"
    assert status.integration == "DeepSeek"


def test_environment_counts_when_alone(tmp_path):
    script = _make_cli(tmp_path, stdout=_table("DeepSeek          DeepSeek                    environment"))
    status = provider_login_status("DeepSeek", _env(script))
    assert status.logged_in is True
    assert status.source == "environment"


def test_unknown_source_listed_but_not_logged_in(tmp_path):
    script = _make_cli(tmp_path, stdout=_table("Foo               Foo                         oauth"))
    env = _env(script)
    assert [item.source for item in list_integrations(env)] == ["oauth"]
    status = provider_login_status("foo", env)
    assert status.logged_in is False
    assert status.source == "oauth"
    assert status.integration == "Foo"
    assert status.error is None


def test_exact_match_not_prefix(tmp_path):
    script = _make_cli(tmp_path, stdout=_table("OpenCode Go       OpenCode Go                 stored"))
    env = _env(script)
    assert provider_login_status("opencode", env).logged_in is False
    assert provider_login_status("opencode-go", env).logged_in is True
    assert provider_login_status("OpenCode_Go", env).logged_in is True


@pytest.mark.skipif(os.name != "nt", reason=WINDOWS_ONLY)
def test_windows_cmd_shim(tmp_path):
    shim = tmp_path / "opencode.cmd"
    shim.write_bytes(b"@echo off\r\necho OpenCode Go       OpenCode Go                 stored\r\n")
    env = dict(os.environ)
    env["OPENCODE_BIN"] = f'"{shim}"'
    items = list_integrations(env)
    assert [(item.integration, item.source) for item in items] == [("OpenCode Go", "stored")]


def test_missing_cli_degrades():
    env = dict(os.environ)
    env["OPENCODE_BIN"] = "definitely-not-installed-opencode-xyz"
    status = provider_login_status("anything", env)
    assert status.logged_in is False
    assert status.error is not None
    assert "OPENCODE_BIN" in status.error
    assert list_integrations(env) == []


def test_timeout_degrades(tmp_path):
    script = _make_cli(tmp_path, sleep=5.0)
    status = provider_login_status("x", _env(script, LOOP_PROVIDER_LOGIN_TIMEOUT="0.2"))
    assert status.logged_in is False
    assert status.error is not None
    assert "超时" in status.error


def _wait_for_pid(pid_file: Path, *, wait_s: float = 5.0) -> int:
    """等孙进程写出 pid 文件（启动有开销，给它一个上限）。"""
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        if pid_file.exists():
            text = pid_file.read_text(encoding="utf-8").strip()
            if text:
                return int(text)
        time.sleep(0.02)
    raise AssertionError("孙进程未写出 pid 文件：无法验证进程树清理")


def _process_exited(pid: int, *, wait_s: float = 5.0) -> bool:
    """Windows：确认 pid 进程已退出（最多等 wait_s 秒）。"""
    import ctypes

    kernel32 = ctypes.windll.kernel32
    synchronize = 0x00100000
    deadline = time.monotonic() + wait_s
    while True:
        handle = kernel32.OpenProcess(synchronize, False, pid)
        if not handle:
            return True
        try:
            if kernel32.WaitForSingleObject(handle, 0) == 0:  # WAIT_OBJECT_0
                return True
        finally:
            kernel32.CloseHandle(handle)
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


@pytest.mark.skipif(os.name != "nt", reason=WINDOWS_ONLY)
@pytest.mark.parametrize("api", ["status", "list"])
def test_timeout_kills_process_tree(tmp_path, monkeypatch, api):
    """超时必须连 .cmd 下的孙进程一起清理：它持有管道时 communicate 会永久阻塞。"""
    pid_file = tmp_path / "grandchild.pid"
    sleeper = tmp_path / "sleepy.py"
    sleeper.write_text(
        "import os, sys, time\n"
        f"open({str(pid_file)!r}, 'w', encoding='utf-8').write(str(os.getpid()))\n"
        "sys.stdout.write('holding-pipe')\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    shim = tmp_path / "opencode.cmd"
    shim.write_bytes(f'@echo off\r\n"{sys.executable}" "{sleeper}"\r\n'.encode("ascii"))
    env = dict(os.environ)
    env["OPENCODE_BIN"] = f'"{shim}"'
    env["LOOP_PROVIDER_LOGIN_TIMEOUT"] = "0.2"

    outcome: dict[str, object] = {}

    def query() -> None:
        if api == "status":
            outcome["result"] = provider_login_status("x", env)
        else:
            outcome["result"] = list_integrations(env)

    box = _install_ready_timeout(monkeypatch, pid_file)
    worker = threading.Thread(target=query, daemon=True)
    worker.start()
    worker.join(timeout=15)
    assert not worker.is_alive(), "查询未在宽限期内返回：超时清理失效（孙进程仍持有管道）"
    assert box["timeout"] == pytest.approx(0.2)  # 超时取自 LOOP_PROVIDER_LOGIN_TIMEOUT

    if api == "status":
        status = outcome["result"]
        assert status.logged_in is False
        assert status.error is not None
        assert "超时" in status.error
    else:
        assert outcome["result"] == []

    pid = _wait_for_pid(pid_file)
    assert _process_exited(pid), "孙进程仍在运行：进程树未被清理"


def _is_taskkill(args) -> bool:
    return isinstance(args, (list, tuple)) and bool(args) and "taskkill" in str(args[0]).lower()


def _install_ready_timeout(monkeypatch, pid_file: Path) -> dict[str, object]:
    """把 CLI 进程的 ``wait`` 换成「孙进程就绪后才报超时」的同步桩。

    直接赌 0.2s 内完成两级进程启动在高负载下会抖：这里等 pid 文件出现
    （事件驱动）再抛 ``TimeoutExpired``，超时路径与真实进程树清理都照常执行。
    返回记录盒：``timeout`` 是被测代码传给 ``wait`` 的原始参数。
    """
    real_popen = subprocess.Popen
    box: dict[str, object] = {"fired": False}

    def factory(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        command = args[0] if args else kwargs.get("args")
        if _is_taskkill(command):
            return process
        real_wait = process.wait

        def wait(timeout=None):
            if not box["fired"]:
                box["timeout"] = timeout
                _wait_for_pid(pid_file, wait_s=10.0)  # 事件驱动：孙进程已写出 pid
                box["fired"] = True
                raise subprocess.TimeoutExpired(cmd=command, timeout=timeout)
            return real_wait(timeout=timeout)

        process.wait = wait
        return process

    monkeypatch.setattr(subprocess, "Popen", factory)
    return box


def _run_with_watchdog(action, *, limit: float = 15.0):
    """后台线程跑 action，断言它在 limit 内返回（超时清理必须有上界）。

    只以线程存活与否判定：`join` 恰好卡在边界时再比较墙钟差值会假失败。
    """
    outcome: dict[str, object] = {}

    def worker() -> None:
        outcome["result"] = action()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout=limit)
    assert not thread.is_alive(), f"未在 {limit}s 内返回：超时清理失去上界"
    return outcome["result"]


def _make_spawning_cli(
    tmp_path: Path, *, stdout: str, exit_code: int | None = 0, hold_s: float = 10.0
) -> tuple[Path, Path]:
    """fake CLI：先写输出，再派生一个继承 stdout、存活 hold_s 秒的孙进程，然后退出。

    返回 (CLI 脚本, 孙进程 pid 文件)。`exit_code=None` 表示不显式退出（正常跑完）。
    """
    pid_file = tmp_path / "holder.pid"
    holder = tmp_path / "holder.py"
    holder.write_text(
        "import os, time\n"
        f"open({str(pid_file)!r}, 'w', encoding='utf-8').write(str(os.getpid()))\n"
        f"time.sleep({hold_s!r})\n",
        encoding="utf-8",
    )
    lines = [
        "import subprocess, sys",
        f"sys.stdout.write({stdout!r})",
        "sys.stdout.flush()",
        f"subprocess.Popen([sys.executable, {str(holder)!r}])",
    ]
    if exit_code is not None:
        lines.append(f"sys.exit({exit_code!r})")
    script = tmp_path / "fake-opencode.py"
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return script, pid_file


def _kill_pid(pid: int) -> None:
    """测试收尾：杀掉孙进程（库在成功路径上不会动它）。"""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False)
    else:
        try:
            os.kill(pid, 9)
        except ProcessLookupError:
            pass


@pytest.mark.parametrize("exit_code", [0, None], ids=["immediate-exit", "normal-exit"])
def test_surviving_grandchild_does_not_block_list(tmp_path, exit_code):
    """孙进程继承 stdout 并存活时，已写完输出的 CLI 退出后必须立刻返回并解析表格。

    旧实现走管道：孙进程持有写端（存活 30s），communicate 等不到 EOF，
    看门狗 10s 会把它抓出来；新实现必须在看门狗内返回。
    """
    script, pid_file = _make_spawning_cli(
        tmp_path,
        stdout=_table("OpenCode Go       OpenCode Go                 stored"),
        exit_code=exit_code,
        hold_s=30.0,
    )
    env = _env(script, LOOP_PROVIDER_LOGIN_TIMEOUT="5")
    items = _run_with_watchdog(lambda: list_integrations(env), limit=10.0)
    assert [(item.integration, item.source) for item in items] == [("OpenCode Go", "stored")]
    _kill_pid(_wait_for_pid(pid_file))


@pytest.mark.skipif(os.name != "nt", reason=WINDOWS_ONLY)
@pytest.mark.parametrize("scenario", ["taskkill-timeout", "taskkill-nonzero", "child-already-exited"])
@pytest.mark.parametrize("api", ["status", "list"])
def test_timeout_cleanup_is_bounded(tmp_path, monkeypatch, scenario, api):
    """taskkill 卡住 / 非零 / 直接子进程先退出时，两个公共 API 仍须按时返回。"""
    monkeypatch.setattr(_process, "REAP_GRACE_S", 0.5)
    pid_file = tmp_path / "grandchild.pid"
    sleeper = tmp_path / "sleepy.py"
    sleeper.write_text(
        "import os, sys, time\n"
        f"open({str(pid_file)!r}, 'w', encoding='utf-8').write(str(os.getpid()))\n"
        "sys.stdout.write('holding-pipe')\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    # child-already-exited 期待「不超时」：给足启动时间，避免 0.2s 抖动成超时。
    env["LOOP_PROVIDER_LOGIN_TIMEOUT"] = "5" if scenario == "child-already-exited" else "0.2"
    if scenario == "child-already-exited":
        launcher = tmp_path / "launcher.py"
        launcher.write_text(
            "import subprocess, sys\n"
            f"subprocess.Popen([sys.executable, {str(sleeper)!r}])\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        env["OPENCODE_BIN"] = f'"{sys.executable}" "{launcher}"'
    else:
        shim = tmp_path / "opencode.cmd"
        shim.write_bytes(f'@echo off\r\n"{sys.executable}" "{sleeper}"\r\n'.encode("ascii"))
        env["OPENCODE_BIN"] = f'"{shim}"'

    box = None
    if scenario != "child-already-exited":
        # 0.2s 超时不再赌进程启动耗时：等孙进程就绪后才由同步桩报超时。
        box = _install_ready_timeout(monkeypatch, pid_file)

    real_run = subprocess.run
    if scenario != "child-already-exited":

        def fake_run(args, *a, **kw):
            if _is_taskkill(args):
                if scenario == "taskkill-timeout":
                    raise subprocess.TimeoutExpired(cmd=args, timeout=kw.get("timeout"))
                return subprocess.CompletedProcess(args, 1)
            return real_run(args, *a, **kw)

        monkeypatch.setattr(subprocess, "run", fake_run)

    if api == "status":
        result = _run_with_watchdog(lambda: provider_login_status("x", env))
        assert result.logged_in is False
        if scenario == "child-already-exited":
            # 文件捕获：直接子进程已正常退出，不再等管道 EOF，所以不需要超时。
            assert result.error is None
        else:
            assert result.error is not None
            assert "超时" in result.error
    else:
        assert _run_with_watchdog(lambda: list_integrations(env)) == []

    if box is not None:
        assert box["timeout"] == pytest.approx(0.2)  # wait 收到的是配置的超时
    pid = _wait_for_pid(pid_file)
    # 这些场景里 taskkill 本身就失效，孙进程由测试负责收尾。
    real_run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, check=False)


def test_nonzero_exit_redacts_stderr(tmp_path):
    secret = "sk-live-TOPSECRET-123"
    stderr = f"api_key={secret}\n" + "x" * 500
    script = _make_cli(tmp_path, stdout="STDOUT-MARKER", stderr=stderr, code=3)
    status = provider_login_status("x", _env(script))
    assert status.logged_in is False
    assert status.error is not None
    assert secret not in status.error
    assert "***" in status.error
    assert "STDOUT-MARKER" not in status.error
    # 精确上界：前缀 + 摘要（≤ STDERR_LIMIT）+ 固定后缀。
    prefix = "`opencode auth list` 失败（退出码 3）："
    suffix = "；请运行 `opencode auth login` 或检查安装。"
    assert status.error == prefix + _stderr_excerpt(stderr) + suffix
    assert len(status.error) <= len(prefix) + STDERR_LIMIT + len(suffix)


def test_require_provider_login(tmp_path):
    script = _make_cli(tmp_path, stdout=_table("OpenCode Go       OpenCode Go                 stored"))
    env = _env(script)
    assert require_provider_login("opencode-go", env).logged_in is True
    with pytest.raises(ProviderLoginError, match="opencode auth login"):
        require_provider_login("opencode", env)


def test_require_provider_login_reports_unknown_source():
    backend = _StaticBackend("acme", [Integration("Acme", "Acme", "oauth", "acme")])
    with pytest.raises(ProviderLoginError, match="stored / environment"):
        require_provider_login("acme", backends=[backend])


def test_custom_backend_via_argument():
    backend = _StaticBackend("acme", [Integration("Acme Cloud", "Acme", "stored", "acme")])
    status = provider_login_status("acme-cloud", backends=[backend])
    assert status.logged_in is True
    assert status.backend == "acme"
    assert status.label == "Acme"


def test_backend_order_beats_source_priority():
    first = _StaticBackend("first", [Integration("Acme", "A", "environment", "first")])
    second = _StaticBackend("second", [Integration("Acme", "A", "stored", "second")])
    status = provider_login_status("acme", backends=[first, second])
    assert status.backend == "first"
    assert status.source == "environment"
    assert status.logged_in is True


def test_backend_order_with_unknown_source():
    first = _StaticBackend("first", [Integration("Acme", "A", "oauth", "first")])
    second = _StaticBackend("second", [Integration("Acme", "A", "stored", "second")])
    status = provider_login_status("acme", backends=[first, second])
    assert status.backend == "first"
    assert status.source == "oauth"
    assert status.logged_in is False


def test_register_backend(monkeypatch):
    monkeypatch.setattr(provider_login, "_REGISTERED_BACKENDS", [])
    monkeypatch.setattr(provider_login, "OpenCodeAuthBackend", _NoopBackend)
    backend = _StaticBackend("acme", [Integration("Acme Cloud", "Acme", "environment", "acme")])
    register_backend(backend)
    assert provider_login.default_backends()[-1] is backend
    status = provider_login_status("acme cloud")
    assert status.logged_in is True
    assert status.backend == "acme"
    assert status.source == "environment"


def test_explicit_empty_backends():
    assert list_integrations({}, backends=[]) == []
    status = provider_login_status("x", {}, backends=[])
    assert status.logged_in is False
    assert status.error is None


def test_backend_failure_does_not_block_later_backend():
    failing = _FailingBackend("failing", OSError(2, "sk-SECRET-OSERROR"))
    good = _StaticBackend("good", [Integration("Acme", "Acme", "stored", "good")])
    status = provider_login_status("acme", backends=[failing, good])
    assert status.logged_in is True
    assert status.backend == "good"
    assert status.error is None
    assert "sk-SECRET-OSERROR" not in repr(status)


def test_backend_failure_degrades_without_leaking():
    failing = _FailingBackend("failing", OSError(2, "sk-SECRET-OSERROR"))
    status = provider_login_status("acme", backends=[failing])
    assert status.logged_in is False
    assert status.error is not None
    assert "sk-SECRET" not in status.error
    assert "OSError" in status.error


def test_backend_timeout_expired_degrades():
    failing = _FailingBackend("slow", subprocess.TimeoutExpired(cmd=["opencode", "auth"], timeout=1))
    status = provider_login_status("acme", backends=[failing])
    assert status.logged_in is False
    assert status.error is not None
    assert "超时" in status.error
    assert "opencode" not in status.error


def test_backend_error_contract_surfaces_safe_message():
    failing = _FailingBackend("conf", LoginBackendError("后端配置缺失，请检查 PATH"))
    status = provider_login_status("acme", backends=[failing])
    assert status.error == "后端配置缺失，请检查 PATH"


def test_redact_keeps_model_names_and_words():
    for text in ("model=sk-testmodel123", "sk-learn-pipeline.py", "TimeoutExpired after 10s"):
        assert redact_secrets(text) == text, text


def test_redact_masks_real_standalone_tokens():
    token = "sk-live-0123456789abcdefghij"
    redacted = redact_secrets(f"blob {token} end")
    assert token not in redacted
    assert "***" in redacted


def test_redact_keeps_parse_error_diagnostics():
    text = "TypeError: unexpected token: 'END OF INPUT'"
    assert redact_secrets(text) == text
    assert redact_secrets("invalid token: 'END OF INPUT'") == "invalid token: 'END OF INPUT'"
    assert redact_secrets("expected token: 'EOF'") == "expected token: 'EOF'"


def test_redact_masks_unclosed_quoted_values():
    for text, mark in (('token: "SECRET-MARK', "SECRET-MARK"), ("password: 'abc", "abc")):
        redacted = redact_secrets(text)
        assert mark not in redacted, text
        assert "***" in redacted, text


def test_redact_masks_quoted_values_with_spaces():
    for text, mark in (('password="two words"', "two words"), ("token: 'my secret pass'", "my secret pass")):
        redacted = redact_secrets(text)
        assert mark not in redacted, text
        assert "***" in redacted, text


def test_redact_still_masks_json_and_quoted_credentials():
    for text in ('{"token": "SECRET"}', 'api_key="SECRET"', "token: 'SECRET'", "token: SECRET"):
        redacted = redact_secrets(text)
        assert "SECRET" not in redacted, text
        assert "***" in redacted, text


SECRET_MARK = "SECRET-MARK"
#: 无已知前缀的长标记：只能靠「不透明长串」层遮蔽。
RAW_MARK = "RAW-MARK-0123456789abcdef"


@pytest.mark.parametrize(
    "stderr",
    [
        pytest.param(f'api_key="{SECRET_MARK}"', id="quoted-value"),
        pytest.param(f'{{"token": "{SECRET_MARK}"}}', id="json"),
        pytest.param(f"Bearer {SECRET_MARK}", id="bearer"),
        pytest.param(f"sk-live-{SECRET_MARK}-0123456789", id="standalone-token"),
        pytest.param(f"secret: {SECRET_MARK}", id="short"),
        pytest.param(f'{{"password": "a\'{SECRET_MARK}"}}', id="mismatched-quotes"),
        pytest.param(f'{{"token": "a\\"{SECRET_MARK}"}}', id="escaped-quote"),
        pytest.param(f'{{"token": "{RAW_MARK}', id="unclosed-quote"),
        pytest.param(f"weird blob {RAW_MARK}", id="unknown-prefix"),
    ],
)
def test_error_never_leaks_stderr_secrets(tmp_path, stderr):
    script = _make_cli(tmp_path, stdout="STDOUT-MARK", stderr=stderr, code=1)
    env = _env(script)
    status = provider_login_status("x", env)
    assert status.error is not None
    for mark in (SECRET_MARK, RAW_MARK):
        assert mark not in status.error
        assert mark not in repr(status)
        assert mark not in repr(status.to_dict())
    assert "STDOUT-MARK" not in repr(status)
    with pytest.raises(ProviderLoginError) as caught:
        require_provider_login("x", env)
    for mark in (SECRET_MARK, RAW_MARK):
        assert mark not in str(caught.value)
        assert mark not in repr(caught.value)
    assert "opencode auth login" in str(caught.value)


def test_unknown_source_not_echoed_in_error(tmp_path):
    script = _make_cli(tmp_path, stdout=_table("Foo               Foo                         token=SECRET"))
    with pytest.raises(ProviderLoginError) as caught:
        require_provider_login("foo", _env(script))
    assert "SECRET" not in str(caught.value)
    assert "SECRET" not in repr(caught.value)
    assert "opencode auth login" in str(caught.value)


@pytest.mark.parametrize("prefix", ['"unclosed', "   ", "sk-SECRET-not-a-real-binary"])
def test_bad_opencode_bin_degrades_safely(prefix):
    env = dict(os.environ)
    env["OPENCODE_BIN"] = prefix
    assert list_integrations(env) == []
    status = provider_login_status("x", env)
    assert status.logged_in is False
    assert status.error is not None
    assert "OPENCODE_BIN" in status.error
    assert "SECRET" not in status.error
    assert "SECRET" not in repr(status)


@pytest.mark.parametrize("raw", ["inf", "+Infinity", "1e999", "nan", "0", "-5", "1e300"])
def test_invalid_timeout_values_fall_back(tmp_path, raw):
    script = _make_cli(tmp_path, stdout=_table("Foo               Foo                         stored"))
    status = provider_login_status("foo", _env(script, LOOP_PROVIDER_LOGIN_TIMEOUT=raw))
    assert status.logged_in is True


@pytest.mark.skipif(os.name != "nt", reason=WINDOWS_ONLY)
def test_cmd_discovered_via_caller_path(tmp_path):
    shim = tmp_path / "opencode.cmd"
    shim.write_bytes(b"@echo off\r\necho Marker            Marker            stored\r\n")
    env = dict(os.environ)
    env["PATH"] = str(tmp_path)
    env["PATHEXT"] = ".CMD"
    env["OPENCODE_BIN"] = "opencode"
    assert [item.integration for item in list_integrations(env)] == ["Marker"]


@pytest.mark.skipif(os.name != "nt", reason=WINDOWS_ONLY)
def test_ps1_only_install_resolves(tmp_path):
    ps1 = tmp_path / "opencode.ps1"
    ps1.write_text("Write-Output 'ignored'\n", encoding="utf-8")
    env = dict(os.environ)
    env["PATH"] = str(tmp_path)
    env["PATHEXT"] = ".CMD"  # 不含 .PS1：解析时也要尝试
    env["OPENCODE_BIN"] = "opencode"
    command = _opencode_command(env)
    assert Path(command[0]).name.lower() == "powershell.exe"
    assert command[1:4] == ["-NoProfile", "-NonInteractive", "-File"]
    assert Path(command[4]).resolve() == ps1.resolve()
    # 显式 .ps1 路径同样命中。
    env["OPENCODE_BIN"] = f'"{ps1}"'
    assert Path(_opencode_command(env)[4]).resolve() == ps1.resolve()


@pytest.mark.skipif(os.name != "nt", reason=WINDOWS_ONLY)
def test_ps1_without_powershell_degrades(tmp_path):
    ps1 = tmp_path / "opencode.ps1"
    ps1.write_text("Write-Output 'ignored'\n", encoding="utf-8")
    env = dict(os.environ)
    env["PATH"] = str(tmp_path)
    for name in [key for key in env if key.lower() == "systemroot"]:
        env.pop(name)  # 既查不到 powershell，也无法从系统目录推导
    env["OPENCODE_BIN"] = f'"{ps1}"'
    assert list_integrations(env) == []
    status = provider_login_status("x", env)
    assert status.logged_in is False
    assert status.error is not None
    assert "PowerShell" in status.error or "OPENCODE_BIN" in status.error


@pytest.mark.skipif(os.name != "nt", reason=WINDOWS_ONLY)
def test_missing_path_does_not_fall_back_to_host():
    env = dict(os.environ)
    env.pop("PATH", None)
    env["OPENCODE_BIN"] = "opencode"
    status = provider_login_status("x", env)
    assert status.logged_in is False
    assert status.error is not None
    assert "OPENCODE_BIN" in status.error


@pytest.mark.skipif(os.name != "nt", reason=WINDOWS_ONLY)
def test_explicit_path_works_without_path_env(tmp_path):
    shim = tmp_path / "opencode.cmd"
    shim.write_bytes(b"@echo off\r\n")
    comspec = os.environ.get("COMSPEC", "cmd.exe")
    command = _opencode_command({"COMSPEC": comspec, "OPENCODE_BIN": str(shim)})
    assert command[:3] == [comspec, "/d", "/c"]
    assert Path(command[3]) == shim


@pytest.mark.skipif(os.name != "nt", reason=WINDOWS_ONLY)
def test_env_keys_are_case_insensitive(tmp_path):
    shim = tmp_path / "opencode.cmd"
    shim.write_bytes(b"@echo off\r\n")
    env = {"Path": str(tmp_path), "PathExt": ".CMD", "OpenCode_Bin": "opencode", "ComSpec": "cmd.exe"}
    command = _opencode_command(env)
    assert command[:3] == ["cmd.exe", "/d", "/c"]
    assert Path(command[3]).name.lower() == "opencode.cmd"


@pytest.mark.skipif(os.name != "nt", reason=WINDOWS_ONLY)
def test_explicit_exe_suffix_is_not_extended(tmp_path):
    tool = tmp_path / "opencode.exe"
    tool.write_bytes(b"")
    env = {"PATH": str(tmp_path), "PATHEXT": ".CMD", "OPENCODE_BIN": str(tool)}
    assert _opencode_command(env) == [str(tool)]


@pytest.mark.skipif(os.name == "nt", reason=POSIX_ONLY)
def test_posix_explicit_path_without_env(tmp_path):
    # 显式绝对路径与 PATH 无关；空 env 也能解析。
    assert _resolve_executable(sys.executable, {}) == sys.executable
    assert _resolve_executable(str(tmp_path / "missing-binary"), {}) is None
    # 裸命令仍依赖 PATH：缺失时安全降级，不回退宿主 PATH。
    assert _resolve_executable("python", {}) is None


@contextmanager
def _forbid_auth_json_reads():
    """拦下 builtins.open、io.open 与 pathlib 的读取入口：任何 auth.json 读取都必须被拦。"""
    original_open = builtins.open
    original_io_open = io.open
    original_path_open = Path.open
    original_read_text = Path.read_text
    original_read_bytes = Path.read_bytes

    def guard(real):
        def wrapped(file, *args, **kwargs):
            if str(file).endswith("auth.json"):
                raise AssertionError("不应读取 auth.json")
            return real(file, *args, **kwargs)

        return wrapped

    builtins.open = guard(original_open)
    io.open = guard(original_io_open)
    Path.open = guard(original_path_open)
    Path.read_text = guard(original_read_text)
    Path.read_bytes = guard(original_read_bytes)
    try:
        yield
    finally:
        builtins.open = original_open
        io.open = original_io_open
        Path.open = original_path_open
        Path.read_text = original_read_text
        Path.read_bytes = original_read_bytes


def _read_via_builtin_open(path):
    with open(path) as handle:
        return handle.read()


@pytest.mark.parametrize(
    "reader",
    [
        pytest.param(_read_via_builtin_open, id="builtins-open"),
        pytest.param(lambda path: path.read_text(), id="read-text"),
        pytest.param(lambda path: path.read_bytes(), id="read-bytes"),
    ],
)
def test_auth_json_guard_catches_real_reads(tmp_path, reader):
    """守卫自检：三种读取路径的「变异」都必须被拦下，主测试才有意义。"""
    auth = tmp_path / "auth.json"
    auth.write_text("{}", encoding="utf-8")
    with _forbid_auth_json_reads(), pytest.raises(AssertionError):
        reader(auth)


def test_never_reads_auth_json(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "auth.json").write_text('{"api_key": "sk-auth-file-SECRET"}', encoding="utf-8")
    script = _make_cli(tmp_path, stdout=_table("OpenCode Go       OpenCode Go                 stored"))
    env = _env(script, HOME=str(home), USERPROFILE=str(home))
    with _forbid_auth_json_reads():
        status = provider_login_status("opencode-go", env)
    assert status.logged_in is True
    assert "sk-auth-file-SECRET" not in repr(status)


@pytest.mark.parametrize("size", [199, 200, 201, 500])
def test_stderr_excerpt_enforces_exact_limit(size):
    excerpt = _stderr_excerpt("a" * size)
    if size <= STDERR_LIMIT:
        assert excerpt == "a" * size
    else:
        assert len(excerpt) == STDERR_LIMIT
        assert excerpt == "a" * (STDERR_LIMIT - 1) + "…"


def test_stderr_excerpt_redacts_before_truncating():
    secret = "SECRET-BOUNDARY"
    excerpt = _stderr_excerpt("x" * 50 + f" api_key={secret}\n" + "x" * 400)
    assert len(excerpt) == STDERR_LIMIT
    assert secret not in excerpt
    assert "***" in excerpt


def test_stderr_excerpt_never_leaks_a_value_cut_by_the_limit():
    # 键在限长边界内、值跨边界：先截断再脱敏会漏出值的前缀。
    excerpt = _stderr_excerpt("x" * 185 + '"token": "SECRETVALUE"')
    assert len(excerpt) <= STDERR_LIMIT
    assert "SEC" not in excerpt
    assert "***" in excerpt
