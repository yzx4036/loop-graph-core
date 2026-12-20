"""debug 子命令：用可 join 的内存管道 fake adapter 演示 DAP 会话。"""

from __future__ import annotations

import argparse
import json
import queue
import threading
from collections import deque
from typing import Any
from unittest.mock import patch

from loop_graph_core.cli import emit_json, runtime_error
from loop_graph_core.debug import cdp as cdp_module
from loop_graph_core.debug.cdp import CDPClient, CDPError
from loop_graph_core.debug.dap import DAPClient, DAPError, encode_message, read_message

from ..common import SubParsers


class _PipeWriter:
    """队列管道写端：每次 write 投递一段 bytes，close 发送 EOF 哨兵。"""

    def __init__(self, target: queue.Queue[bytes | None]) -> None:
        self._target = target
        self._closed = False

    def write(self, data: bytes) -> int:
        if self._closed:
            raise ValueError("memory pipe writer 已关闭")
        self._target.put(bytes(data))
        return len(data)

    def flush(self) -> None:
        """队列写入即时可见，无需额外 flush。"""

    def close(self) -> None:
        """发送 EOF 并关闭写端。"""
        if not self._closed:
            self._closed = True
            self._target.put(None)


class _PipeReader:
    """支持 readline/read 的队列管道读端，按 DAP 字节流语义拼接消息。"""

    def __init__(self, source: queue.Queue[bytes | None]) -> None:
        self._source = source
        self._buffer = bytearray()
        self._eof = False

    def _fill(self) -> None:
        """取下一块管道数据；EOF 后不再阻塞。"""
        if self._eof:
            return
        chunk = self._source.get()
        if chunk is None:
            self._eof = True
        else:
            self._buffer.extend(chunk)

    def readline(self) -> bytes:
        """读到换行或 EOF，供 DAP Content-Length 头解析。"""
        while b"\n" not in self._buffer and not self._eof:
            self._fill()
        newline = self._buffer.find(b"\n")
        if newline >= 0:
            result = bytes(self._buffer[: newline + 1])
            del self._buffer[: newline + 1]
            return result
        result = bytes(self._buffer)
        self._buffer.clear()
        return result

    def read(self, size: int = -1) -> bytes:
        """读取指定字节数；不足时等待后续帧数据或 EOF。"""
        if size < 0:
            while not self._eof:
                self._fill()
            size = len(self._buffer)
        while len(self._buffer) < size and not self._eof:
            self._fill()
        result = bytes(self._buffer[:size])
        del self._buffer[:size]
        return result


def _memory_pipe() -> tuple[_PipeReader, _PipeWriter, _PipeReader, _PipeWriter]:
    """构造 client→adapter 与 adapter→client 两条单向内存管道。"""
    requests: queue.Queue[bytes | None] = queue.Queue()
    responses: queue.Queue[bytes | None] = queue.Queue()
    return _PipeReader(responses), _PipeWriter(requests), _PipeReader(requests), _PipeWriter(responses)


def _adapter_loop(
    reader: _PipeReader,
    writer: _PipeWriter,
    *,
    release_first_response: threading.Event | None = None,
    half_frame: bool = False,
) -> None:
    """fake adapter 按 Content-Length 读请求并写响应、事件。"""
    first = True
    seen_commands: list[str] = []
    try:
        while True:
            request = read_message(reader)
            if request is None:
                return
            command = request.get("command")
            seq = request.get("seq")
            if half_frame:
                writer.write(b"Content-Length: 40\r\n\r\n{\"type\":\"response\"")
                return
            if release_first_response is not None and first:
                first = False
                if not release_first_response.wait(10.0):
                    return
            expected_commands = (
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
            )
            expected = expected_commands[min(len(seen_commands), len(expected_commands) - 1)]
            seen_commands.append(command)
            arguments = request.get("arguments", {})
            reason = None
            if command != expected:
                reason = f"命令顺序错误：预期 {expected!r}，实际 {command!r}"
            elif command == "setBreakpoints" and (
                arguments.get("source", {}).get("path") != "demo.py"
                or not arguments.get("breakpoints")
                or arguments["breakpoints"][0].get("line") != 12
            ):
                reason = "setBreakpoints 参数错误"
            elif command == "stackTrace" and arguments.get("threadId") != 1:
                reason = "stackTrace threadId 错误"
            elif command == "scopes" and arguments.get("frameId") != 101:
                reason = "scopes frameId 错误"
            elif command == "variables" and arguments.get("variablesReference") != 501:
                reason = "variablesReference 错误"
            elif command in ("next", "stepIn", "stepOut") and arguments.get("threadId") != 1:
                reason = f"{command} threadId 错误"
            elif command not in expected_commands:
                reason = f"未知 DAP 命令：{command!r}"

            body: dict[str, Any] = {}
            if reason is not None:
                writer.write(
                    encode_message(
                        {
                            "type": "response",
                            "request_seq": seq,
                            "command": command,
                            "success": False,
                            "message": reason,
                        }
                    )
                )
                return
            if command == "initialize":
                body = {"supportsConfigurationDoneRequest": True, "supportsStepIn": True}
            elif command == "setBreakpoints":
                requested = request.get("arguments", {}).get("breakpoints", [])
                body = {"breakpoints": [{"verified": True, **bp} for bp in requested]}
            elif command == "stackTrace":
                body = {
                    "stackFrames": [
                        {"id": 101, "name": "main", "line": 12, "source": {"path": "demo.py"}}
                    ],
                    "totalFrames": 1,
                }
            elif command == "scopes":
                body = {"scopes": [{"name": "Locals", "variablesReference": 501, "expensive": False}]}
            elif command == "variables":
                body = {"variables": [{"name": "answer", "value": "42", "type": "int"}]}
            elif command in ("next", "stepIn", "stepOut"):
                body = {"threadId": 1, "allThreadsContinued": True}
            writer.write(
                encode_message(
                    {
                        "type": "response",
                        "request_seq": seq,
                        "command": command,
                        "success": True,
                        "body": body,
                    }
                )
            )
            if command == "configurationDone":
                writer.write(
                    encode_message(
                        {
                            "type": "event",
                            "event": "stopped",
                            "body": {"reason": "breakpoint", "threadId": 1, "allThreadsStopped": True},
                        }
                    )
                )
            if command == "disconnect":
                return
    finally:
        writer.close()


def _dap_session(*, timeout_demo: bool = False, half_frame: bool = False) -> dict[str, Any]:
    """跑完整 fake DAP 会话并确保 adapter 线程在所有路径都可 join。"""
    client_reader, client_writer, adapter_reader, adapter_writer = _memory_pipe()
    release_response = threading.Event() if timeout_demo else None
    adapter = threading.Thread(
        target=_adapter_loop,
        args=(adapter_reader, adapter_writer),
        kwargs={"release_first_response": release_response, "half_frame": half_frame},
        name="fake-dap-adapter",
        daemon=True,
    )
    adapter.start()
    client = DAPClient(client_reader, client_writer, timeout=0.2 if timeout_demo else 1.0)
    client.start()
    steps: list[dict[str, Any]] = []
    try:
        if timeout_demo or half_frame:
            try:
                client.initialize(adapter_id="fake")
            except DAPError:
                if timeout_demo and release_response is not None:
                    release_response.set()
                raise
            raise RuntimeError("异常演示意外成功")
        initialized = client.initialize(adapter_id="fake")
        steps.append({"step": "initialize", "capabilities": initialized.get("body", {})})
        breakpoints = client.set_breakpoints("demo.py", [{"line": 12}])
        steps.append({"step": "setBreakpoints", "verified": breakpoints["breakpoints"][0]["verified"]})
        client.configuration_done()
        stopped = client.wait_event("stopped")
        steps.append({"step": "configurationDone", "event": stopped["event"], "reason": stopped["body"]["reason"]})
        stack = client.stack_trace(1)
        frame = stack["stackFrames"][0]
        steps.append({"step": "stackTrace", "frame": frame["name"], "line": frame["line"]})
        scopes = client.scopes(frame["id"])
        scope = scopes["scopes"][0]
        steps.append({"step": "scopes", "name": scope["name"], "variables_reference": scope["variablesReference"]})
        variables = client.variables(scope["variablesReference"])
        steps.append({"step": "variables", "name": variables["variables"][0]["name"], "value": variables["variables"][0]["value"]})
        for command, call in (("next", client.next_), ("stepIn", client.step_in), ("stepOut", client.step_out)):
            response = call(1)
            body = response.get("body", {})
            steps.append(
                {
                    "step": command,
                    "thread_id": body.get("threadId"),
                    "success": response.get("success") is True
                    and body.get("allThreadsContinued") is True,
                }
            )
        disconnected = client.disconnect()
        steps.append({"step": "disconnect", "success": disconnected.get("success")})
        return {"steps": steps}
    finally:
        if release_response is not None:
            release_response.set()
        client_writer.close()
        adapter.join(timeout=10.0)
        client.join(timeout=1.0)
        if adapter.is_alive():
            adapter_writer.close()
            adapter.join(timeout=1.0)


def _cmd_dap(args: argparse.Namespace) -> int:
    """运行 fake DAP 正常会话或两个协议失败演示。"""
    try:
        payload = _dap_session(timeout_demo=args.timeout, half_frame=args.half_frame)
    except DAPError as exc:
        if args.timeout or args.half_frame:
            return runtime_error(str(exc))
        return runtime_error(f"DAP 会话失败：{exc}")
    emit_json({"status": "ok", "steps": payload["steps"]})
    return 0


class _FakeCDPTransport:
    """可注入 CDP transport：乱序响应、事件入队、并发状态与 close 均可观测。"""

    def __init__(
        self,
        *,
        both_senders_ready: threading.Event | None = None,
        timeout_mode: bool = False,
        block_close: bool = False,
    ) -> None:
        self._both_senders_ready = both_senders_ready
        self._timeout_mode = timeout_mode
        self._block_close = block_close
        self._pending: deque[str] = deque()
        self._current_id: int | None = None
        self._lock = threading.Lock()
        self._active = 0
        self.max_active = 0
        self.close_count = 0
        self.close_started = threading.Event()
        self.close_release = threading.Event()
        self.close_finished = threading.Event()
        self.first_request_sent = threading.Event()
        self.requests: list[dict[str, Any]] = []

    def settimeout(self, timeout: float) -> None:
        """记录客户端提供的 deadline；fake recv 本身即时确定。"""
        if timeout <= 0:
            raise TimeoutError("fake CDP deadline expired")

    def send(self, payload: str) -> None:
        """接收请求；首个响应前先返回事件和未来 id，再返回当前 id。"""
        request = json.loads(payload)
        with self._lock:
            self.requests.append(request)
            self._active += 1
            self.max_active = max(self.max_active, self._active)
            self._current_id = request["id"]
            if request["id"] == 1:
                self.first_request_sent.set()
            if self._timeout_mode:
                return
            if request["id"] == 1:
                self._pending.extend(
                    [
                        json.dumps({"method": "Page.loadEventFired", "params": {"timestamp": 9.0}}),
                        json.dumps({"method": "Runtime.consoleAPICalled", "params": {"type": "log"}}),
                        json.dumps({"id": 2, "result": {"reply_for": "future", "response_id": 2}}),
                    ]
                )
            self._pending.append(
                json.dumps(
                    {
                        "id": request["id"],
                        "result": {"reply_for": request["method"], "response_id": request["id"]},
                    }
                )
            )

    def recv(self) -> str:
        """返回排定的事件 / 响应，并在当前 request id 命中后结束临界区。"""
        if self._timeout_mode:
            raise TimeoutError("fake adapter intentionally withholds response")
        if (
            self._current_id == 1
            and self._both_senders_ready is not None
            and not self._both_senders_ready.wait(1.0)
        ):
            raise TimeoutError("第二个调用没有尝试获取 CDP 串行锁")
        message = self._pending.popleft()
        decoded = json.loads(message)
        if decoded.get("id") == self._current_id:
            with self._lock:
                self._active -= 1
        return message

    def close(self) -> None:
        """可被事件阻塞，用于确认 client.close 有界且只关闭一次。"""
        self.close_count += 1
        self.close_started.set()
        if self._block_close:
            self.close_release.wait(1.0)
        self.close_finished.set()


def _cdp_session() -> dict[str, Any]:
    """跑两个并发 CDP 请求并核对响应 id、事件队列及 close 生命周期。"""
    second_lock_attempt = threading.Event()
    transport = _FakeCDPTransport(both_senders_ready=second_lock_attempt, block_close=True)
    client = CDPClient("ws://fake.invalid/devtools", transport_factory=lambda _url, _timeout: transport)
    results: dict[str, dict[str, Any]] = {}
    failures: list[str] = []
    original_acquire = client._acquire

    def observed_acquire(deadline: float, timeout: float, what: str) -> None:
        if "Page.enable" in what:
            second_lock_attempt.set()
        original_acquire(deadline, timeout, what)

    client._acquire = observed_acquire  # type: ignore[method-assign]

    def send_one(method: str) -> None:
        try:
            if method == "Page.enable" and not transport.first_request_sent.wait(1.0):
                raise TimeoutError("首个请求没有进入 fake transport")
            results[method] = client.send(method, {"demo": True})
        except Exception as exc:  # noqa: BLE001 - 测试剧本汇总线程异常为可读错误
            failures.append(f"{method}: {type(exc).__name__}: {exc}")

    threads = [
        threading.Thread(target=send_one, args=(method,), name=f"fake-cdp-{index}", daemon=True)
        for index, method in enumerate(("Runtime.enable", "Page.enable"))
    ]
    threads[0].start()
    if not transport.first_request_sent.wait(1.0):
        second_lock_attempt.set()
        raise CDPError("首个 CDP 请求未送达 fake transport")
    threads[1].start()
    try:
        for thread in threads:
            thread.join(timeout=1.5)
        if any(thread.is_alive() for thread in threads) or failures:
            raise CDPError(f"并发 CDP 请求未能收敛：{failures}")
    finally:
        second_lock_attempt.set()
    if any(result["reply_for"] != method for method, result in results.items()):
        raise CDPError(f"CDP 响应 id 与请求不匹配：{results}")

    waited_event = client.wait_event("Runtime.consoleAPICalled", timeout=0.1)
    popped_event = client.pop_event("Page.loadEventFired")
    close_thread = threading.Thread(
        target=client.close, kwargs={"timeout": 0.02}, name="cdp-close-demo", daemon=True
    )
    close_thread.start()
    close_thread.join(timeout=0.5)
    if close_thread.is_alive() or not transport.close_started.wait(0.5):
        raise CDPError("CDP close 未在限定时间内返回")
    bounded = not transport.close_finished.is_set()
    transport.close_release.set()
    if not transport.close_finished.wait(0.5):
        raise CDPError("fake transport close 未完成")
    client.close(timeout=0.02)
    return {
        "request_ids": {method: result["response_id"] for method, result in sorted(results.items())},
        "request_id_matched": True,
        "max_active_exchanges": transport.max_active,
        "events": [waited_event["method"], popped_event["method"] if popped_event else None],
        "event_queue_empty": client.pop_event() is None,
        "close_bounded": bounded,
        "close_idempotent": transport.close_count == 1,
    }


def _cmd_cdp(args: argparse.Namespace) -> int:
    """运行 CDP fake transport，或演示缺依赖 / 超时错误。"""
    if args.missing_dependency:
        import_module = cdp_module.importlib.import_module

        def missing_websocket(name: str, package: str | None = None) -> Any:
            if name == "websocket":
                raise ImportError("simulated missing websocket-client")
            return import_module(name, package)

        try:
            with patch.object(cdp_module.importlib, "import_module", side_effect=missing_websocket):
                CDPClient("ws://fake.invalid/devtools").send("Runtime.enable")
        except CDPError as exc:
            return runtime_error(str(exc))
        return runtime_error("缺依赖演示意外成功")
    if args.timeout:
        transport = _FakeCDPTransport(timeout_mode=True)
        client = CDPClient(
            "ws://fake.invalid/devtools",
            transport_factory=lambda _url, _timeout: transport,
            timeout=0.03,
        )
        try:
            client.send("Runtime.enable")
        except CDPError as exc:
            return runtime_error(str(exc))
        finally:
            client.close(timeout=0.02)
        return runtime_error("超时演示意外成功")
    emit_json({"status": "ok", **_cdp_session()})
    return 0


def register(subparsers: SubParsers) -> None:
    """注册 `debug dap` 与 `debug cdp` 的 fake transport 演示。"""
    group = subparsers.add_parser("debug", help="调试协议 fake transport 演示（迭代 14 已实现）")
    sub = group.add_subparsers(dest="debug_command", required=True)
    dap = sub.add_parser("dap", help="内存管道 DAP 会话")
    modes = dap.add_mutually_exclusive_group()
    modes.add_argument("--timeout", action="store_true", help="adapter 延迟响应导致超时")
    modes.add_argument("--half-frame", action="store_true", help="adapter 发送半截 Content-Length 帧")
    dap.set_defaults(func=_cmd_dap)
    cdp = sub.add_parser("cdp", help="CDP fake transport 会话（请求 / 事件 / 并发 / 关闭）")
    cdp_modes = cdp.add_mutually_exclusive_group()
    cdp_modes.add_argument("--timeout", action="store_true", help="fake transport 不返回响应")
    cdp_modes.add_argument(
        "--missing-dependency", action="store_true", help="模拟缺少 websocket-client 可选依赖"
    )
    cdp.set_defaults(func=_cmd_cdp)
