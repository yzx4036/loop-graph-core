"""debug.dap：帧编解码、错误模型、fake adapter 会话、并发与进程清理。

阻塞 / 超时 / 关闭类用例一律经 :func:`run_bounded` 或显式 watchdog 线程执行：
硬上限独立于被测 deadline，回归成无限等待时测试会在固定上限内失败，
随后由 finally 解除阻塞、回收线程，pytest 仍能继续后续用例。
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading

import pytest

from loop_graph_core.debug import DAPClient, DAPError, encode_message, read_message

# --- 测试基础设施 --------------------------------------------------------------

def run_bounded(fn, *, limit: float = 10.0):
    """在 daemon 线程里跑 ``fn``；硬上限内没返回就让测试失败。

    失败时线程是 daemon，不会拖住解释器；调用方负责在 finally 里解除阻塞
    （关闭管道、设置 Event），使遗留线程能自行退出并被 join 回收。
    """
    box: dict[str, object] = {}

    def target() -> None:
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 - 原样带回主线程
            box["error"] = exc

    thread = threading.Thread(target=target, daemon=True, name="bounded-op")
    thread.start()
    thread.join(limit)
    if thread.is_alive():
        pytest.fail(f"操作在 {limit:g}s 硬上限内未返回")
    if "error" in box:
        raise box["error"]
    return box.get("result")


def test_watchdog_fails_hanging_operation():
    """watchdog 自身可用：永不返回的操作会在固定上限内失败而不是挂死。"""
    with pytest.raises(pytest.fail.Exception, match="硬上限"):
        run_bounded(lambda: threading.Event().wait(0.5), limit=0.05)


def _started_client(reader, writer=None, *, timeout: float = 5.0) -> DAPClient:
    client = DAPClient(reader, io.BytesIO() if writer is None else writer, timeout=timeout)
    client.start()
    return client


def _join_disconnect(client: DAPClient, *, limit: float = 5.0) -> bool:
    """等内部 disconnect 线程结束（测试回收用，白盒访问私有句柄）。"""
    thread = client._disconnect_thread
    if thread is None:
        return True
    thread.join(limit)
    return not thread.is_alive()


def _close(client: DAPClient, *, timeout: float = 0.05) -> None:
    """在 watchdog 里跑 close：回归成永久阻塞时测试限时失败而不是挂死整个 pytest。"""
    run_bounded(lambda: client.close(timeout=timeout), limit=10.0)


# --- 帧编解码 ------------------------------------------------------------------


def test_encode_message_counts_utf8_bytes():
    payload = {"type": "event", "event": "output", "body": {"output": "中文输出 ✓"}}
    frame = encode_message(payload)
    header, _, body = frame.partition(b"\r\n\r\n")
    assert header == f"Content-Length: {len(body)}".encode("ascii")
    assert body == json.dumps(payload, ensure_ascii=False).encode("utf-8")
    # 多字节体：字节长度大于字符长度，头里必须写字节数。
    assert len(body) > len(json.dumps(payload, ensure_ascii=False))


def test_encode_read_roundtrip_multibyte():
    payload = {"seq": 1, "type": "response", "body": {"value": "断点已命中"}}
    stream = io.BytesIO(encode_message(payload))
    assert read_message(stream) == payload
    assert read_message(stream) is None  # 一条消息之后是干净 EOF


def test_read_message_consecutive_frames():
    payloads = [
        {"seq": 1, "type": "request", "command": "中文命令"},
        {"seq": 2, "type": "response", "request_seq": 1, "success": True},
    ]
    stream = io.BytesIO(b"".join(encode_message(payload) for payload in payloads))
    assert [read_message(stream), read_message(stream)] == payloads
    assert read_message(stream) is None


def test_read_message_tolerates_extra_headers_and_lf():
    frame = b"Content-Type: application/json\r\nContent-Length: 2\n\n{}"
    assert read_message(io.BytesIO(frame)) == {}


# --- 错误模型 ------------------------------------------------------------------


def test_clean_eof_returns_none():
    assert read_message(io.BytesIO(b"")) is None


def test_half_header_raises():
    with pytest.raises(DAPError, match="头部中途结束"):
        read_message(io.BytesIO(b"Content-Length: 5\r\n"))


def test_half_body_raises():
    with pytest.raises(DAPError, match="正文中途结束"):
        read_message(io.BytesIO(b"Content-Length: 10\r\n\r\nabc"))


def test_missing_content_length_raises():
    with pytest.raises(DAPError, match="Content-Length"):
        read_message(io.BytesIO(b"Content-Type: application/json\r\n\r\n{}"))


@pytest.mark.parametrize(
    "value",
    [b"nope", b"-1", b"1.5", b"+2", b"0_2", b"-0", b"", str(sys.maxsize + 1).encode()],
)
def test_invalid_content_length_raises(value):
    with pytest.raises(DAPError, match="Content-Length"):
        read_message(io.BytesIO(b"Content-Length: " + value + b"\r\n\r\n{}"))


@pytest.mark.parametrize("second", [b"2", b"3"])
def test_duplicate_content_length_raises(second):
    frame = b"Content-Length: 2\r\nContent-Length: " + second + b"\r\n\r\n{}"
    with pytest.raises(DAPError, match="Content-Length"):
        read_message(io.BytesIO(frame))


def test_huge_content_length_raises_dap_error():
    # 5000 位纯数字：int() 会撞上 Python 的整数字符串转换上限，必须仍报 DAPError。
    frame = b"Content-Length: " + b"9" * 5000 + b"\r\n\r\n"
    with pytest.raises(DAPError, match="Content-Length"):
        read_message(io.BytesIO(frame))


def test_non_ascii_header_raises():
    frame = "Content-Length: 2\r\nX-Note: 中文\r\n\r\n{}".encode()
    with pytest.raises(DAPError, match="非 ASCII"):
        read_message(io.BytesIO(frame))


def test_invalid_json_raises():
    with pytest.raises(DAPError, match="合法 JSON"):
        read_message(io.BytesIO(b"Content-Length: 3\r\n\r\n{x?"))


def test_non_object_json_raises():
    with pytest.raises(DAPError, match="不是 JSON 对象"):
        read_message(io.BytesIO(b"Content-Length: 2\r\n\r\n[]"))


# --- fake adapter -------------------------------------------------------------


def response(request, *, success=True, body=None, message=None):
    """构造一条针对 ``request`` 的 DAP 响应。"""
    reply = {
        "type": "response",
        "request_seq": request["seq"],
        "command": request["command"],
        "success": success,
    }
    if body is not None:
        reply["body"] = body
    if message is not None:
        reply["message"] = message
    return reply


def default_handler(request):
    """最小的 fake adapter 行为：覆盖会话全链路用到的命令。"""
    command = request["command"]
    if command == "initialize":
        return [
            response(request, body={"supportsConfigurationDoneRequest": True}),
            {"type": "event", "event": "initialized"},
        ]
    if command == "setBreakpoints":
        return [response(request, body={"breakpoints": [{"id": 1, "verified": True, "line": 7}]})]
    if command == "setExceptionBreakpoints":
        return [response(request, body={"breakpoints": [{"id": 2, "verified": True}]})]
    if command == "stackTrace":
        return [response(request, body={"stackFrames": [{"id": 42, "name": "main", "line": 3}]})]
    if command == "scopes":
        return [response(request, body={"scopes": [{"name": "Locals", "variablesReference": 9}]})]
    if command == "variables":
        return [response(request, body={"variables": [{"name": "x", "value": "1"}]})]
    if command == "next":
        return [
            response(request),
            {"type": "event", "event": "stopped", "body": {"reason": "step"}},
        ]
    return [response(request)]


class FakeAdapter(threading.Thread):
    """最小 DAP adapter：从管道读请求，把 handler 返回的消息写回。"""

    def __init__(self, reader, writer, handler):
        super().__init__(name="fake-dap-adapter", daemon=True)
        self._reader = reader
        self._writer = writer
        self._handler = handler
        self._seq = 0
        self.served: list[dict] = []

    def run(self):
        try:
            while True:
                message = read_message(self._reader)
                if message is None:
                    return
                self.served.append(message)
                for reply in self._handler(message):
                    self._seq += 1
                    reply.setdefault("seq", self._seq)
                    self._writer.write(encode_message(reply))
                    self._writer.flush()
        except (DAPError, OSError, ValueError):
            return


class dap_session:
    """用两对匿名管道搭一个 client↔fake adapter 的内存会话。

    退出时按序收尾：客户端 close（disconnect）→ 回收内部 disconnect 线程 →
    关闭客户端写端给 adapter EOF → 等 adapter 线程 → 关闭 adapter 写端给
    客户端读线程 EOF → join。
    """

    def __init__(self, handler=default_handler, *, timeout=5.0, client_id="test-client"):
        self._handler = handler
        self._timeout = timeout
        self._client_id = client_id

    def __enter__(self):
        to_adapter_r, to_adapter_w = os.pipe()
        to_client_r, to_client_w = os.pipe()
        self._adapter_reader = os.fdopen(to_adapter_r, "rb")
        self._client_writer = os.fdopen(to_adapter_w, "wb")
        self._client_reader = os.fdopen(to_client_r, "rb")
        self._adapter_writer = os.fdopen(to_client_w, "wb")
        self.adapter = FakeAdapter(self._adapter_reader, self._adapter_writer, self._handler)
        self.adapter.start()
        self.client = DAPClient(
            self._client_reader,
            self._client_writer,
            timeout=self._timeout,
            client_id=self._client_id,
        )
        self.client.start()
        return self.client, self.adapter

    def __exit__(self, *exc_info):
        try:
            _close(self.client, timeout=1.0)  # close 也可能阻塞：由 watchdog 限时
        finally:
            _join_disconnect(self.client)
            self._client_writer.close()  # adapter 读到 EOF
            self.adapter.join(2.0)
            self._adapter_writer.close()  # 客户端读线程读到 EOF
            self.client.join(2.0)
            for stream in (self._adapter_reader, self._client_reader):
                stream.close()


# --- 会话 ----------------------------------------------------------------------


def test_fake_adapter_session_roundtrip():
    with dap_session() as (client, adapter):
        init = client.initialize(adapter_id="fake-adapter")
        assert init["body"]["supportsConfigurationDoneRequest"] is True
        sent = adapter.served[0]["arguments"]
        assert sent["clientID"] == sent["clientName"] == "test-client"
        assert sent["adapterID"] == "fake-adapter"

        breakpoints = client.set_breakpoints("E:/proj/main.py", [{"line": 7}])
        assert breakpoints["breakpoints"][0]["verified"] is True
        client.set_exception_breakpoints(["uncaught"])
        client.configuration_done()
        assert adapter.served[1]["arguments"]["source"]["path"] == "E:/proj/main.py"

        assert client.wait_event("initialized")["event"] == "initialized"
        client.launch({"program": "main.py"})

        frames = client.stack_trace(1)["stackFrames"]
        assert frames[0]["id"] == 42
        scopes = client.scopes(frames[0]["id"])["scopes"]
        variables = client.variables(scopes[0]["variablesReference"])["variables"]
        assert variables == [{"name": "x", "value": "1"}]

        client.next_(1)
        assert client.wait_event("stopped")["body"] == {"reason": "step"}


def test_failed_request_raises_with_command_name():
    def handler(request):
        return [response(request, success=False, message="boom: bad breakpoint")]

    with dap_session(handler) as (client, _adapter):
        with pytest.raises(DAPError, match="explode") as info:
            client.send_request("explode")
        assert "boom: bad breakpoint" in str(info.value)


def test_wait_false_then_take_response():
    state: dict[str, int] = {}

    def handler(request):
        if request["command"] == "launch":
            state["launch"] = request["seq"]
            return []  # 像 debugpy 一样，先压着不回包
        if request["command"] == "configurationDone":
            replies = [response(request)]
            if "launch" in state:
                replies.append(
                    {
                        "type": "response",
                        "request_seq": state.pop("launch"),
                        "command": "launch",
                        "success": True,
                        "body": {"ok": True},
                    }
                )
            return replies
        return [response(request)]

    with dap_session(handler) as (client, _adapter):
        seq = client.launch({"program": "main.py"}, wait=False)
        assert isinstance(seq, int)
        assert client.take_response(seq, timeout=0.0) is None  # 还没回包
        client.configuration_done()
        late = client.take_response(seq, timeout=2.0)
        assert late is not None
        assert late["request_seq"] == seq
        assert late["success"] is True


def test_late_failed_response_is_returned_raw():
    state: dict[str, int] = {}

    def handler(request):
        if request["command"] == "launch":
            state["launch"] = request["seq"]
            return []
        if request["command"] == "configurationDone":
            replies = [response(request)]
            if "launch" in state:
                replies.append(
                    {
                        "type": "response",
                        "request_seq": state.pop("launch"),
                        "command": "launch",
                        "success": False,
                        "message": "cannot launch",
                        "body": {"error": 1},
                    }
                )
            return replies
        return [response(request)]

    with dap_session(handler) as (client, _adapter):
        seq = client.launch({}, wait=False)
        client.configuration_done()
        late = client.take_response(seq, timeout=2.0)
        assert late is not None
        assert late["success"] is False
        assert late["message"] == "cannot launch"
        assert late["body"] == {"error": 1}
        assert client.take_response(seq, timeout=0.0) is None  # 取走即删除


def test_event_queue_out_of_order_and_consumed():
    def handler(request):
        return [
            {"type": "event", "event": "output", "body": {"output": "1"}},
            {"type": "event", "event": "stopped", "body": {"reason": "breakpoint"}},
            {"type": "event", "event": "output", "body": {"output": "2"}},
            response(request),
        ]

    with dap_session(handler) as (client, _adapter):
        client.send_request("emit")
        assert client.wait_event("stopped")["body"] == {"reason": "breakpoint"}
        assert client.wait_event("output")["body"] == {"output": "1"}
        assert client.wait_event("output")["body"] == {"output": "2"}
        with pytest.raises(DAPError, match="超时"):  # 取走即删除
            run_bounded(lambda: client.wait_event("stopped", timeout=0.05))


# --- 写完整帧（M2） -------------------------------------------------------------


class ShortWriter:
    """每次最多写 3 字节，模拟允许短写的无缓冲流。"""

    def __init__(self):
        self.buffer = bytearray()
        self.calls = 0

    def write(self, data):
        self.calls += 1
        chunk = bytes(data[:3])
        self.buffer.extend(chunk)
        return len(chunk)

    def flush(self):
        pass


def test_short_writes_are_looped_into_complete_frames():
    writer = ShortWriter()
    client = DAPClient(io.BytesIO(b""), writer, timeout=0.1)
    assert client.send_request("第一", {"text": "中文"}, wait=False) == 1
    assert client.send_request("第二", {"text": "再次"}, wait=False) == 2
    assert writer.calls > 2
    stream = io.BytesIO(bytes(writer.buffer))
    first, second = read_message(stream), read_message(stream)
    assert [first["seq"], second["seq"]] == [1, 2]
    assert [first["command"], second["command"]] == ["第一", "第二"]
    assert first["arguments"] == {"text": "中文"}
    assert read_message(stream) is None


@pytest.mark.parametrize("result", [0, None])
def test_no_progress_write_raises(result):
    class StuckWriter:
        """零进展；超过上限就报错，回归成无限重试时也不会留下永久自旋线程。"""

        MAX_CALLS = 100

        def __init__(self):
            self.calls = 0

        def write(self, data):
            self.calls += 1
            if self.calls > self.MAX_CALLS:
                raise OSError("stuck writer: too many zero-progress retries")
            return result

        def flush(self):
            pass

    writer = StuckWriter()
    client = DAPClient(io.BytesIO(b""), writer, timeout=0.1)
    with pytest.raises(DAPError, match="无进展"):
        run_bounded(lambda: client.send_request("x", wait=False), limit=5.0)
    assert writer.calls == 1  # 不重试、不死循环、不报成功


def test_partial_write_failure_poisons_connection():
    class FailingWriter:
        def __init__(self):
            self.calls = 0

        def write(self, data):
            self.calls += 1
            if self.calls == 1:
                return 3
            raise OSError("pipe broke")

        def flush(self):
            pass

    writer = FailingWriter()
    client = DAPClient(io.BytesIO(b""), writer, timeout=0.1)
    with pytest.raises(DAPError, match="pipe broke"):
        client.send_request("x", wait=False)
    calls = writer.calls
    with pytest.raises(DAPError, match="连接已损坏"):
        client.send_request("y", wait=False)
    assert writer.calls == calls  # 不再往坏连接写


# --- 超时 / 连接关闭 / 读线程异常 ------------------------------------------------


def test_send_request_timeout():
    read_fd, write_fd = os.pipe()
    reader = os.fdopen(read_fd, "rb")
    keep_open = os.fdopen(write_fd, "wb")  # 不写数据也不关，读线程一直阻塞
    client = DAPClient(reader, io.BytesIO(), timeout=0.05)
    client.start()
    try:
        with pytest.raises(DAPError, match="超时"):
            run_bounded(lambda: client.send_request("slow"))
    finally:
        keep_open.close()
        assert client.join(5.0)
        reader.close()


def test_send_request_after_connection_closed():
    client = _started_client(io.BytesIO(b""))
    with pytest.raises(DAPError, match="连接已关闭"):
        run_bounded(lambda: client.send_request("anything"))
    assert client.join(5.0)


def test_reader_failure_surfaces_as_dap_error():
    client = _started_client(io.BytesIO(b"Content-Length: 5\r\n\r\nab"))
    with pytest.raises(DAPError, match="读线程失败"):
        run_bounded(lambda: client.send_request("anything"))


def test_boolean_request_seq_is_rejected():
    frame = encode_message({"type": "response", "request_seq": True, "command": "x", "success": True})
    client = _started_client(io.BytesIO(frame))
    with pytest.raises(DAPError, match="读线程失败"):
        run_bounded(lambda: client.send_request("anything"))


def test_disconnect_swallows_errors():
    class BrokenWriter:
        def write(self, data):
            raise OSError("pipe closed")

        def flush(self):
            pass

    client = DAPClient(io.BytesIO(b""), BrokenWriter(), timeout=0.05)
    client.start()
    assert run_bounded(lambda: client.disconnect()) == {}
    assert client.join(5.0)


# --- take_response 的终止语义（M3） ---------------------------------------------


def test_take_response_returns_cached_response_after_eof():
    frame = encode_message({"type": "response", "request_seq": 7, "command": "x", "success": True})
    client = _started_client(io.BytesIO(frame))  # 响应之后立即 EOF
    late = run_bounded(lambda: client.take_response(7, timeout=5.0))
    assert late is not None and late["success"] is True


def test_take_response_reports_closed_connection():
    client = _started_client(io.BytesIO(b""))
    with pytest.raises(DAPError, match="连接已关闭"):
        run_bounded(lambda: client.take_response(99, timeout=5.0))
    assert client.join(5.0)


def test_take_response_reports_reader_failure():
    client = _started_client(io.BytesIO(b"Content-Length: 5\r\n\r\nab"))
    with pytest.raises(DAPError, match="读线程失败"):
        run_bounded(lambda: client.take_response(99, timeout=5.0))


def test_take_response_poll_returns_none_while_connection_open():
    read_fd, write_fd = os.pipe()
    reader = os.fdopen(read_fd, "rb")
    keep_open = os.fdopen(write_fd, "wb")
    client = DAPClient(reader, io.BytesIO(), timeout=5.0)
    client.start()
    try:
        assert run_bounded(lambda: client.take_response(1, timeout=0.05)) is None
    finally:
        keep_open.close()
        assert client.join(5.0)
        reader.close()


# --- 进程清理（M5） -------------------------------------------------------------


class FakeProcess:
    """鸭子类型的 Popen 替身：记录调用；可脚本化 terminate 异常与退出时机。"""

    def __init__(
        self,
        *,
        alive: bool = True,
        exits_after_terminate: bool = True,
        terminate_error: BaseException | None = None,
    ):
        self.calls: list[str] = []
        self._alive = alive
        self._exits_after_terminate = exits_after_terminate
        self._terminate_error = terminate_error

    def poll(self):
        return None if self._alive else 0

    def terminate(self):
        self.calls.append("terminate")
        if self._terminate_error is not None:
            error, self._terminate_error = self._terminate_error, None
            raise error
        if self._exits_after_terminate:
            self._alive = False

    def kill(self):
        self.calls.append("kill")
        self._alive = False

    def wait(self, timeout=None):
        self.calls.append("wait")
        if self._alive:
            raise subprocess.TimeoutExpired("fake", timeout)
        return 0


def _closed_client(process):
    client = DAPClient(io.BytesIO(b""), io.BytesIO(), timeout=0.05, process=process)
    client.start()
    return client


def test_close_kills_process_that_ignores_terminate():
    process = FakeProcess(exits_after_terminate=False)
    client = _closed_client(process)
    _close(client)
    assert process.calls == ["terminate", "wait", "kill", "wait"]
    _close(client)  # 已确认退出：不重复杀
    assert process.calls == ["terminate", "wait", "kill", "wait"]


def test_close_leaves_exited_process_alone():
    process = FakeProcess(exits_after_terminate=True)
    client = _closed_client(process)
    _close(client)
    assert process.calls == ["terminate", "wait"]


def test_close_ignores_process_that_already_exited():
    process = FakeProcess(alive=False)
    client = _closed_client(process)
    _close(client)
    _close(client)
    assert process.calls == []


class SlowProcess(FakeProcess):
    """前两次 wait 超时：第一次 close 杀不死，第二次 close 才确认退出。"""

    def __init__(self):
        super().__init__(exits_after_terminate=False)
        self._timeouts_left = 2

    def kill(self):
        self.calls.append("kill")  # 杀不死：要等脚本化的 wait 超时耗尽后才退出

    def wait(self, timeout=None):
        self.calls.append("wait")
        if self._timeouts_left > 0:
            self._timeouts_left -= 1
            raise subprocess.TimeoutExpired("fake", timeout)
        self._alive = False
        return 0


def test_close_retries_process_that_stays_alive():
    process = SlowProcess()
    client = _closed_client(process)
    _close(client)
    assert process.calls == ["terminate", "wait", "kill", "wait"]  # 未确认退出：保留引用
    _close(client)
    assert process.calls == ["terminate", "wait", "kill", "wait", "terminate", "wait"]
    _close(client)
    assert len(process.calls) == 6  # 确认退出后不再重试


def test_close_survives_terminate_error():
    process = FakeProcess(exits_after_terminate=False, terminate_error=OSError("denied"))
    client = _closed_client(process)
    _close(client)
    # terminate 抛 OSError 不阻断后续 kill 回收
    assert process.calls == ["terminate", "wait", "kill", "wait"]
    _close(client)
    assert len(process.calls) == 4


def test_close_sends_disconnect_once():
    writer = io.BytesIO()
    client = DAPClient(io.BytesIO(b""), writer, timeout=0.05)
    client.start()
    _close(client, timeout=0.2)
    _close(client, timeout=0.2)
    assert _join_disconnect(client)
    stream = io.BytesIO(writer.getvalue())
    frame = read_message(stream)
    assert frame["type"] == "request"
    assert frame["command"] == "disconnect"
    assert read_message(stream) is None  # 只有一帧 disconnect


# --- close 的有界退出（M1） -----------------------------------------------------


class BlockingWriter:
    """write() 阻塞到 release 被设置（模拟 adapter 停止读取），自带上限防泄漏。"""

    def __init__(self):
        self.release = threading.Event()
        self.entered = threading.Event()
        self.frames: list[bytes] = []

    def write(self, data):
        self.entered.set()
        self.release.wait(30.0)
        self.frames.append(bytes(data))
        return len(data)

    def flush(self):
        pass


def test_close_is_bounded_when_disconnect_write_blocks():
    writer = BlockingWriter()
    process = FakeProcess(exits_after_terminate=False)
    client = DAPClient(io.BytesIO(b""), writer, timeout=10.0, process=process)
    client.start()
    try:
        _close(client, timeout=0.2)
        assert "terminate" in process.calls and "kill" in process.calls
    finally:
        writer.release.set()
        assert _join_disconnect(client)


def test_close_is_bounded_while_write_lock_is_held():
    writer = BlockingWriter()
    process = FakeProcess(exits_after_terminate=False)
    client = DAPClient(io.BytesIO(b""), writer, timeout=0.2, process=process)
    client.start()
    errors: list[BaseException] = []

    def hold() -> None:
        try:
            client.send_request("hold")
        except BaseException as exc:  # noqa: BLE001 - 预期在 finally 释放后失败
            errors.append(exc)

    holder = threading.Thread(target=hold, daemon=True)
    try:
        holder.start()
        assert writer.entered.wait(5.0), "发送线程没有进入 write"
        _close(client, timeout=0.2)
        assert "terminate" in process.calls and "kill" in process.calls
    finally:
        writer.release.set()
        holder.join(5.0)
        assert not holder.is_alive()
        assert _join_disconnect(client)
    assert errors and isinstance(errors[0], DAPError)


# --- 并发 ----------------------------------------------------------------------


def test_concurrent_requests_keep_their_responses():
    with dap_session() as (client, adapter):
        errors: list[BaseException] = []
        received: list[int] = []
        barrier = threading.Barrier(2)

        def worker(command: str) -> None:
            try:
                barrier.wait(5)
                for _ in range(20):
                    reply = client.send_request(command)
                    assert reply["command"] == command
                    received.append(reply["request_seq"])
            except BaseException as exc:  # noqa: BLE001 - 汇总到主线程断言
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(name,), daemon=True)
            for name in ("ping-a", "ping-b")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
            assert not thread.is_alive(), "并发工作线程未在硬上限内结束"

        assert errors == []
        assert len(received) == 40
        assert len(set(received)) == 40  # seq 不串
        seqs = [message["seq"] for message in adapter.served]
        assert seqs == sorted(seqs)  # 落盘顺序与 seq 一致（写锁内取号）
