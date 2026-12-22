"""#49 的边界测试：C05 / S01 / G08 / G09 / G10 / G11。

与各模块自己的测试文件分开，集中覆盖「流式上限 / 有界 / 环境来源」这类横切契约。
"""

from __future__ import annotations

import io
import json
import os
import sys

import pytest

# --- G08：各摄取路径的流式上限 ---------------------------------------------------


def test_dap_header_and_body_are_bounded():
    """G08：DAP 头部行 / 正文超长即中止，不按声明长度无界缓冲。"""
    from loop_graph_core.debug.dap import (
        MAX_BODY_BYTES,
        MAX_HEADER_LINE_BYTES,
        DAPError,
        read_message,
    )

    huge_header = io.BytesIO(b"X-Long: " + b"a" * (MAX_HEADER_LINE_BYTES + 1) + b"\r\n\r\n")
    with pytest.raises(DAPError, match="上限"):
        read_message(huge_header)
    huge_body = io.BytesIO(b"Content-Length: " + str(MAX_BODY_BYTES + 1).encode() + b"\r\n\r\n")
    with pytest.raises(DAPError, match="正文超过上限"):
        read_message(huge_body)


def test_cdp_message_and_event_queue_are_bounded(monkeypatch):
    """G08：单条 CDP 消息超长即中止；事件队列是环形上限（保留最新）。"""
    import loop_graph_core.debug.cdp as cdp_mod
    from loop_graph_core.debug.cdp import CDPClient, CDPError

    class FakeTransport:
        def __init__(self, messages):
            self.messages = list(messages)

        def send(self, payload):
            pass

        def recv(self):
            return self.messages.pop(0)

        def settimeout(self, timeout):
            pass

        def close(self):
            pass

    monkeypatch.setattr(cdp_mod, "MAX_MESSAGE_CHARS", 8)
    client = CDPClient(
        "ws://x", transport_factory=lambda url, timeout: FakeTransport(['{"id": 1, "result": {}}'])
    )
    with pytest.raises(CDPError, match="超过上限"):
        client.send("Runtime.enable")

    monkeypatch.setattr(cdp_mod, "MAX_MESSAGE_CHARS", 16 * 1024 * 1024)
    monkeypatch.setattr(cdp_mod, "MAX_EVENTS", 2)
    events = [json.dumps({"method": "Event", "params": {"n": n}}) for n in range(5)]
    transport = FakeTransport([*events, '{"id": 1, "result": {}}'])
    client = CDPClient("ws://x", transport_factory=lambda url, timeout: transport)
    client.send("Runtime.enable")  # 等待响应期间收到 5 个事件
    assert client.pop_event()["params"]["n"] == 3
    assert client.pop_event()["params"]["n"] == 4
    assert client.pop_event() is None


def test_sse_event_is_bounded():
    """G08：单个 SSE 事件的 data 超过上限立刻中止。"""
    from loop_graph_core.llm import MAX_SSE_EVENT_CHARS, LLMResponseError, iter_sse

    with pytest.raises(LLMResponseError, match="上限"):
        list(iter_sse([b"data: " + b"x" * (MAX_SSE_EVENT_CHARS + 1) + b"\n"]))


def test_login_capture_is_bounded():
    """G08：登录输出按上限回读，超长注明截断。"""
    from loop_graph_core.provider_login import _read_capture

    text = _read_capture(io.StringIO("x" * 100), limit=10)
    assert text.startswith("x" * 10)
    assert "截断" in text
    assert _read_capture(io.StringIO("ok"), limit=10) == "ok"


# --- G09：subscription CLI 兜底的契约 --------------------------------------------


def test_cli_body_over_limit_is_rejected():
    """G09：JSON 经 argv 传递，超长直接拒绝并提示 HTTP 通道。"""
    import loop_graph_core.subscription as sub_mod
    from loop_graph_core.llm import LLMPermanentError
    from loop_graph_core.subscription import OpenCodeServerLLM

    llm = OpenCodeServerLLM(
        env={"OPENCODE_BIN": f'"{sys.executable}"', "PATH": os.environ.get("PATH", "")},
        backends=[],
        login_provider=None,
    )
    with pytest.raises(LLMPermanentError, match="上限"):
        llm._post_cli(b"x" * (sub_mod.CLI_BODY_LIMIT + 1))


def test_login_check_is_cached_per_instance(monkeypatch):
    """G09：同一实例内登录检查只探测一次。"""
    import loop_graph_core.subscription as sub_mod
    from loop_graph_core.subscription import OpenCodeServerLLM

    calls = []
    monkeypatch.setattr(
        sub_mod, "require_provider_login", lambda provider, env, backends=None: calls.append(provider)
    )
    llm = OpenCodeServerLLM(
        base_url="http://x",
        transport=lambda url, body: b'{"data": {"text": "hi"}}',
        backends=[],
    )
    assert llm.complete("s", "u") == "hi"
    assert llm.complete("s", "u") == "hi"
    assert calls == ["opencode-go"]


# --- G10：注入的 env 是覆盖项，不是完整环境 ---------------------------------------


def test_subscription_cli_child_env_merges_os_environ(monkeypatch):
    """G10：subscription 子进程环境 = os.environ ⊕ env。"""
    import loop_graph_core.subscription as sub_mod
    from loop_graph_core._process import ProcessResult
    from loop_graph_core.subscription import OpenCodeServerLLM

    monkeypatch.setenv("INHERITED_MARKER", "from-os-environ")
    captured = {}

    def fake_run(command, **kwargs):
        captured.update(kwargs)
        return ProcessResult(returncode=0, output="ok")

    monkeypatch.setattr(sub_mod, "run_process", fake_run)
    llm = OpenCodeServerLLM(
        env={"OPENCODE_BIN": f'"{sys.executable}"', "CUSTOM_MARKER": "override", "PATH": os.environ.get("PATH", "")},
        backends=[],
        login_provider=None,
    )
    assert llm._post_cli(b"{}") == b"ok"
    assert captured["env"]["INHERITED_MARKER"] == "from-os-environ"
    assert captured["env"]["CUSTOM_MARKER"] == "override"


def test_auth_list_child_env_merges_os_environ(monkeypatch):
    """G10：provider_login 子进程环境 = os.environ ⊕ env。"""
    from loop_graph_core import provider_login

    monkeypatch.setenv("INHERITED_MARKER", "from-os-environ")
    captured = {}

    class FakeProcess:
        returncode = 0

        def __init__(self, command, **kwargs):
            captured.update(kwargs)

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(provider_login.subprocess, "Popen", FakeProcess)
    provider_login._run_auth_list(["opencode", "auth", "list"], {"CUSTOM_MARKER": "override"})
    assert captured["env"]["INHERITED_MARKER"] == "from-os-environ"
    assert captured["env"]["CUSTOM_MARKER"] == "override"


# --- G11：chat_from_env 的配置来源 ----------------------------------------------


def test_chat_from_env_reads_all_config_from_given_env(monkeypatch):
    """G11：max_retries 也读传入的 env，而不是 os.environ。"""
    from loop_graph_core.llm import chat_from_env

    monkeypatch.setenv("LOOP_LLM_MAX_RETRIES", "5")
    chat = chat_from_env({"LOOP_LLM_PROVIDER": "openai-compatible", "LOOP_LLM_MAX_RETRIES": "0"})
    assert chat.max_retries == 0


def test_chat_from_env_invalid_config_raises():
    """G11：显式设置但非法的配置明确报错，不静默回落。"""
    from loop_graph_core.llm import LLMConfigError, chat_from_env

    with pytest.raises(LLMConfigError):
        chat_from_env({"LOOP_LLM_PROVIDER": "openai-compatible", "LOOP_LLM_TIMEOUT": "abc"})
    with pytest.raises(LLMConfigError):
        chat_from_env({"LOOP_LLM_PROVIDER": "openai-compatible", "LOOP_LLM_MAX_RETRIES": "-1"})


# --- 二轮 must_fix（#49：M1 M2 M3 M4 M5 M6 M7 M8 M10 O1）-----------------------


def _path_env(**overrides: str) -> dict[str, str]:
    """带 PATH 的最小 env（命令解析只看传入 env；子进程环境再与 os.environ 合并）。"""
    return {"PATH": os.environ.get("PATH", ""), **overrides}


def test_stdin_write_does_not_block_timeout():
    """M1：子进程不读 stdin 且输入大于管道容量时，仍按 timeout 有界返回。"""
    import time

    from loop_graph_core._process import run

    started = time.monotonic()
    result = run(
        f'"{sys.executable}" -c "import time; time.sleep(30)"',
        shell=True,
        input_text="x" * (4 * 1024 * 1024),
        timeout=1,
    )
    elapsed = time.monotonic() - started
    assert result.timed_out is True
    assert elapsed < 12  # timeout + 清理宽限 + 收尾，远小于子进程的 30s


def test_cli_timeout_reports_unclean_cleanup(monkeypatch):
    """M2：subscription 在进程树清理未确认成功时把它带进错误说明。"""
    import loop_graph_core.subscription as sub_mod
    from loop_graph_core._process import ProcessResult
    from loop_graph_core.subscription import OpenCodeServerLLM

    monkeypatch.setattr(
        sub_mod, "run_process", lambda *a, **k: ProcessResult(returncode=-1, output="", timed_out=True, cleanup_ok=False)
    )
    llm = OpenCodeServerLLM(env=_path_env(OPENCODE_BIN=f'"{sys.executable}"'), backends=[], login_provider=None)
    with pytest.raises(sub_mod.LLMTransientError, match="未确认成功"):
        llm._post_cli(b"{}")


def test_auth_list_timeout_reports_unclean_cleanup(monkeypatch):
    """M2：provider_login 在进程树清理未确认成功时把它带进错误说明。"""
    import subprocess

    from loop_graph_core import provider_login

    class FakeProcess:
        returncode = None

        def __init__(self, command, **kwargs):
            pass

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="opencode", timeout=timeout)

    monkeypatch.setattr(provider_login.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(provider_login, "_terminate_tree", lambda process: False)
    with pytest.raises(provider_login.LoginBackendError, match="未确认成功"):
        provider_login._run_auth_list(["opencode", "auth", "list"], {})


def test_dap_header_read_is_bounded_by_size():
    """M3：头部行按上限读取（readline(size)），不是先整行缓冲。"""
    from loop_graph_core.debug.dap import MAX_HEADER_LINE_BYTES, DAPError, read_message

    class RecordingStream(io.BytesIO):
        def __init__(self, data):
            super().__init__(data)
            self.sizes = []

        def readline(self, size=-1):
            self.sizes.append(size)
            return super().readline(size)

    stream = RecordingStream(b"X-Long: " + b"a" * (MAX_HEADER_LINE_BYTES + 10))
    with pytest.raises(DAPError, match="上限"):
        read_message(stream)
    assert stream.sizes
    assert all(0 < size <= MAX_HEADER_LINE_BYTES + 1 for size in stream.sizes)


def test_sse_empty_data_lines_count_toward_limit(monkeypatch):
    """M4：空 data 行也计入事件上限（含拼接分隔符），不能靠空行绕过。"""
    import loop_graph_core.llm as llm_mod

    monkeypatch.setattr(llm_mod, "MAX_SSE_EVENT_CHARS", 10)
    with pytest.raises(llm_mod.LLMResponseError, match="上限"):
        list(llm_mod.iter_sse(iter([b"data:\n"] * 12)))


def test_sse_single_line_is_bounded(monkeypatch):
    """M4：单条原始行超限即中止。"""
    import loop_graph_core.llm as llm_mod

    monkeypatch.setattr(llm_mod, "MAX_SSE_LINE_BYTES", 8)
    with pytest.raises(llm_mod.LLMResponseError, match="单行"):
        list(llm_mod.iter_sse([b"data: " + b"x" * 10]))


def test_websocket_transport_rejects_oversized_message(monkeypatch):
    """M5：默认 WebSocket 传输在把消息交给协议层之前就拒绝超限消息。"""
    import loop_graph_core.debug.cdp as cdp_mod
    from loop_graph_core.debug.cdp import CDPError, _WebSocketTransport

    class FakeWebSocket:
        class WebSocketTimeoutException(Exception):
            pass

        class WebSocketException(Exception):
            pass

    class FakeConnection:
        def recv(self):
            return "x" * 20

    monkeypatch.setattr(cdp_mod, "MAX_MESSAGE_CHARS", 8)
    transport = _WebSocketTransport(FakeConnection(), FakeWebSocket())
    with pytest.raises(CDPError, match="超过上限"):
        transport.recv()


def test_cli_command_line_limit_is_platform_bound(monkeypatch):
    """M6：整条命令行超平台上限时在启动前拒绝并提示 HTTP 通道。"""
    import loop_graph_core.subscription as sub_mod
    from loop_graph_core.subscription import OpenCodeServerLLM

    assert (sub_mod.MAX_COMMAND_LINE_CHARS == 30_000) is (os.name == "nt")
    llm = OpenCodeServerLLM(env=_path_env(OPENCODE_BIN=f'"{sys.executable}"'), backends=[], login_provider=None)
    monkeypatch.setattr(sub_mod, "MAX_COMMAND_LINE_CHARS", 10)
    with pytest.raises(sub_mod.LLMPermanentError, match="命令行"):
        llm._post_cli(b"{}")


def test_login_cache_invalidates_when_env_changes(monkeypatch):
    """M7：环境变化后同一实例重新探测登录（缓存按环境指纹）。"""
    import loop_graph_core.subscription as sub_mod
    from loop_graph_core.subscription import OpenCodeServerLLM

    calls = []
    monkeypatch.setattr(
        sub_mod, "require_provider_login", lambda provider, env, backends=None: calls.append(provider)
    )
    env = {"LOOP_MARKER": "1"}
    llm = OpenCodeServerLLM(
        base_url="http://x",
        transport=lambda url, body: b'{"data": {"text": "hi"}}',
        env=env,
        backends=[],
    )
    assert llm.complete("s", "u") == "hi"
    assert llm.complete("s", "u") == "hi"
    assert calls == ["opencode-go"]
    env["OPENCODE_BIN"] = "changed"  # 环境变了：必须重新探测
    llm.complete("s", "u")
    assert calls == ["opencode-go", "opencode-go"]


@pytest.mark.parametrize(("status", "error_name"), [(500, "LLMTransientError"), (401, "LLMPermanentError")])
def test_cli_error_classification_matches_http_channel(tmp_path, status, error_name):
    """M8：CLI stderr 的 5xx 归瞬时、4xx 归永久（与 HTTP 通道同口径）。"""
    import loop_graph_core.subscription as sub_mod
    from loop_graph_core.subscription import OpenCodeServerLLM

    script = tmp_path / f"opencode-{status}.py"
    script.write_text(
        "import sys\n" f"sys.stderr.write('HTTP {status}\\n')\n" "sys.exit(1)\n",
        encoding="utf-8",
    )
    llm = OpenCodeServerLLM(
        env=_path_env(OPENCODE_BIN=f'"{sys.executable}" "{script}"'), backends=[], login_provider=None
    )
    with pytest.raises(getattr(sub_mod, error_name)):
        llm._post_cli(b"{}")


def test_run_inherits_stdin_without_input(monkeypatch):
    """M10：input_text=None 时 stdin 保持继承（旧 run_cmd / CLI 兜底的行为）。"""
    import subprocess

    import loop_graph_core._process as process_mod

    captured = {}

    class FakeProcess:
        returncode = 0

        def __init__(self, command, **kwargs):
            captured.update(kwargs)
            self.stdout = io.StringIO("")
            self.stderr = io.StringIO("")
            self.stdin = None

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(process_mod.subprocess, "Popen", FakeProcess)
    process_mod.run(["echo", "hi"])
    assert captured["stdin"] is None  # 继承，不是 DEVNULL
    captured.clear()
    process_mod.run(["echo", "hi"], input_text="x")
    assert captured["stdin"] == subprocess.PIPE


def test_tail_collector_is_bounded():
    """O1：有界尾部缓冲：内部驻留量不随总输出增长。"""
    from loop_graph_core._process import _TailCollector

    collector = _TailCollector(100)
    chunk = "chunk-0123456789;"
    for _ in range(10_000):
        collector.push(chunk)
    text, truncated = collector.result()
    assert truncated is True
    assert len(text) <= 100
    assert text.endswith(chunk)
    assert collector._size <= 100 + len(chunk)  # 内部驻留量有界

