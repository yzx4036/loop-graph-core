"""调试会话协议基类：DAP（Debug Adapter Protocol）客户端。

DAP 是跑在字节流上的 JSON 消息，用 ``Content-Length`` 头分帧。本模块只实现
客户端，并且与传输无关：``reader`` / ``writer`` 是二进制文件对象，子进程管道、
内存缓冲、socket 的 ``makefile`` 都能直接接入；具体 debugger adapter 的映射
留在下游。

客户端模型：后台读线程把响应按 ``request_seq`` 存进表、把事件入队，
请求方在 ``Condition`` 上等待；所有失败（半截帧、非法头、超时、连接关闭、
请求 ``success=false``、读线程异常）统一抛 :class:`DAPError`。
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from typing import Any, BinaryIO, Literal, cast, overload

from ..errors import ProtocolFailure


class DAPError(RuntimeError, ProtocolFailure):
    """adapter 发来垃圾数据、请求失败，或连接失去响应。"""


def encode_message(payload: Mapping[str, Any]) -> bytes:
    """把一条 DAP 消息编码成 ``Content-Length`` 帧。

    body 是 UTF-8 编码的 JSON（不转义非 ASCII 字符），头里的长度按字节数计，
    因此中文等多字节内容也正确。
    """
    body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
    return b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body


def _clip(value: str, limit: int = 32) -> str:
    """截断超长头值，避免把几千位数字塞进错误信息。"""
    text = value if len(value) <= limit else value[:limit] + "…"
    return repr(text)


#: 单条消息的读取上限：单个头部行 / 头部总量 / 正文（G08：超长即中止，不无界缓冲）。
MAX_HEADER_LINE_BYTES = 8 * 1024
MAX_HEADERS_BYTES = 64 * 1024
MAX_BODY_BYTES = 16 * 1024 * 1024


def read_message(stream: BinaryIO) -> dict[str, Any] | None:
    """从二进制流读一条带帧消息。

    干净 EOF（一条消息都没开始）返回 ``None``；以下情况抛 :class:`DAPError`：
    头部中途断开、头部行 / 头部总量 / 正文超过上限（G08）、非 ASCII 头、缺少/重复/
    非法的 ``Content-Length``（只接受 ASCII 十进制数字且不超过本平台可读取范围）、
    正文半截、正文不是合法 JSON 或不是 JSON 对象。
    """
    headers: dict[str, str] = {}
    started = False
    header_bytes = 0
    while True:
        # M3：按上限读取，绝不先整行缓冲再检查。
        try:
            line = stream.readline(MAX_HEADER_LINE_BYTES + 1)
        except TypeError:
            # 非标准流（自定义 readline 不接受 size，如示例里的内存管道）：
            # 只能整行读取后再检查，长度保证降级为「事后判定」。
            line = stream.readline()
        if not line:
            if started:
                raise DAPError("DAP 流在头部中途结束")
            return None
        header_bytes += len(line)
        if len(line) > MAX_HEADER_LINE_BYTES or header_bytes > MAX_HEADERS_BYTES:
            raise DAPError(f"DAP 头超过上限（单行 {MAX_HEADER_LINE_BYTES} / 总量 {MAX_HEADERS_BYTES} 字节）")
        if line in (b"\r\n", b"\n"):
            break
        started = True
        try:
            name, _, value = line.decode("ascii").partition(":")
        except UnicodeDecodeError as exc:
            raise DAPError(f"DAP 头包含非 ASCII 字节：{line!r}") from exc
        name = name.strip().lower()
        value = value.strip()
        if name == "content-length" and name in headers:
            raise DAPError(f"DAP 头重复：Content-Length {headers[name]!r} 与 {value!r}")
        headers[name] = value
    length = headers.get("content-length")
    if length is None:
        raise DAPError(f"DAP 消息缺少 Content-Length 头：{headers}")
    if not length.isascii() or not length.isdigit():
        raise DAPError(f"非法的 Content-Length：{_clip(length)}（只接受 ASCII 十进制数字）")
    try:
        size = int(length)
    except (ValueError, OverflowError):
        # Python 对超长整数字符串有转换上限（int_max_str_digits）：统一按非法长度报。
        raise DAPError(f"非法的 Content-Length：{_clip(length)}（数字过长，无法转换）") from None
    if size > sys.maxsize:
        raise DAPError(f"非法的 Content-Length：{_clip(length)}（超出本平台可读取范围）")
    if size > MAX_BODY_BYTES:
        # G08：正文上限即中止，绝不按 Content-Length 无界缓冲。
        raise DAPError(f"DAP 正文超过上限：Content-Length {size} > {MAX_BODY_BYTES} 字节")
    body = stream.read(size) or b""
    while len(body) < size:
        chunk = stream.read(size - len(body))
        if not chunk:
            raise DAPError("DAP 流在消息正文中途结束")
        body += chunk
    try:
        message = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DAPError(f"DAP 消息正文不是合法 JSON：{exc}") from exc
    if not isinstance(message, dict):
        raise DAPError(f"DAP 消息不是 JSON 对象：{message!r}")
    return message


class DAPClient:
    """后台读线程 + Condition 的同步请求/响应客户端。

    ``reader`` / ``writer`` 是二进制文件对象（如子进程的 stdout/stdin）。
    响应按 ``request_seq`` 关联；事件入队，由 :meth:`wait_event` 按名消费。
    传入 ``process`` 时，:meth:`close` 负责收尾：disconnect → join → terminate/kill。
    """

    def __init__(
        self,
        reader: BinaryIO,
        writer: BinaryIO,
        *,
        timeout: float = 10.0,
        client_id: str = "loop-graph-core",
        process: subprocess.Popen | None = None,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self.timeout = timeout
        self.client_id = client_id
        self._process = process
        self._seq = 0
        self._condition = threading.Condition()
        # 写锁与 condition 分离：写管道可能阻塞（adapter 暂不读），
        # 不能因此挡住读线程投递响应/事件。
        self._write_lock = threading.Lock()
        self._write_error: DAPError | None = None
        self._responses: dict[int, dict[str, Any]] = {}
        self._events: list[dict[str, Any]] = []
        self._closed = False
        self._error: BaseException | None = None
        self._started = False
        self._disconnect_sent = False
        self._disconnect_thread: threading.Thread | None = None
        self._protocol_error: BaseException | None = None
        self._thread = threading.Thread(target=self._read_loop, name="dap-reader", daemon=True)

    # -- 基础设施 -------------------------------------------------------

    def start(self) -> None:
        """启动后台读线程（只允许一次）。"""
        if self._started:
            raise DAPError("DAP 读线程已启动，不能重复 start()")
        self._started = True
        self._thread.start()

    def _read_loop(self) -> None:
        try:
            while True:
                message = read_message(self._reader)
                if message is None:
                    break
                kind = message.get("type")
                with self._condition:
                    if kind == "response":
                        request_seq = message.get("request_seq")
                        if not isinstance(request_seq, int) or isinstance(request_seq, bool):
                            raise DAPError(f"DAP 响应缺少整数 request_seq：{message!r}")
                        self._responses[request_seq] = message
                    elif kind == "event":
                        self._events.append(message)
                    self._condition.notify_all()
        except BaseException as exc:  # noqa: BLE001 - 读线程的任何异常都交给等待方统一报 DAPError
            with self._condition:
                self._error = exc
                self._condition.notify_all()
        finally:
            with self._condition:
                self._closed = True
                self._condition.notify_all()

    def _deadline_error(self, what: str, timeout: float) -> DAPError:
        """把「等不到」拆成三种可区分的 DAPError：读线程失败 / 连接关闭 / 超时。"""
        if self._error is not None:
            return DAPError(f"DAP 读线程失败：{self._error}")
        if self._closed:
            return DAPError(f"等待 {what} 时 DAP 连接已关闭")
        return DAPError(f"等待 {what} 超时（{timeout:g}s）")

    # -- 请求 / 响应 ----------------------------------------------------

    @overload
    def send_request(
        self,
        command: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        wait: Literal[True] = True,
    ) -> dict[str, Any]: ...

    @overload
    def send_request(
        self,
        command: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        wait: Literal[False],
    ) -> int: ...

    @overload
    def send_request(
        self,
        command: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        wait: bool,
    ) -> dict[str, Any] | int: ...

    def send_request(
        self,
        command: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
        wait: bool = True,
    ) -> dict[str, Any] | int:
        """发一条请求。

        ``wait=True`` 返回成功响应；``success=false`` 抛含命令名的
        :class:`DAPError`。``wait=False`` 只写入并返回 ``seq``，响应事后用
        :meth:`take_response` 取：``launch`` 这类 adapter 要等
        ``configurationDone`` 才回包，阻塞等待会死锁。
        """
        return self._send(command, arguments, timeout=timeout, wait=wait, lock_timeout=None)

    def _send(
        self,
        command: str,
        arguments: Mapping[str, Any] | None,
        *,
        timeout: float | None,
        wait: bool,
        lock_timeout: float | None,
    ) -> dict[str, Any] | int:
        """``send_request`` 的内部形态：``lock_timeout`` 供关闭路径有界退出。"""
        timeout = self.timeout if timeout is None else timeout
        if lock_timeout is None:
            acquired = self._write_lock.acquire()
        elif lock_timeout <= 0:
            acquired = self._write_lock.acquire(blocking=False)
        else:
            acquired = self._write_lock.acquire(timeout=lock_timeout)
        if not acquired:
            raise DAPError(f"等待写锁超时（{lock_timeout:g}s），放弃发送 DAP 请求 {command!r}")
        try:
            if self._write_error is not None:
                # 上一次写入已失败：连接上可能残留半帧，继续写只会污染后续帧。
                raise DAPError(f"DAP 连接已损坏，拒绝继续写入：{self._write_error}")
            # 在写锁内取号：seq 顺序与落盘顺序一致。
            with self._condition:
                self._seq += 1
                seq = self._seq
            message: dict[str, Any] = {"seq": seq, "type": "request", "command": command}
            if arguments:
                message["arguments"] = dict(arguments)
            try:
                self._write_frame(encode_message(message), command)
            except DAPError as exc:
                self._write_error = exc
                raise
        finally:
            self._write_lock.release()
        if not wait:
            return seq
        with self._condition:
            deadline = time.monotonic() + timeout
            while seq not in self._responses:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closed or self._error is not None:
                    raise self._deadline_error(f"DAP 请求 {command!r} 的响应", timeout)
                self._condition.wait(remaining)
            response = self._responses.pop(seq)
        if not response.get("success", False):
            detail = response.get("message") or response.get("body") or response
            raise DAPError(f"DAP 请求 {command!r} 失败：{detail}")
        return response

    def _write_frame(self, frame: bytes, command: str) -> None:
        """循环写完整帧：短写继续，零进展 / None / 异常统一 DAPError。"""
        sent = 0
        while sent < len(frame):
            try:
                written = self._writer.write(frame[sent:])
            except (OSError, ValueError) as exc:
                raise DAPError(
                    f"写入 DAP 请求 {command!r} 失败（已写 {sent}/{len(frame)} 字节）：{exc}"
                ) from exc
            if written is None or written <= 0:
                raise DAPError(
                    f"写入 DAP 请求 {command!r} 无进展"
                    f"（已写 {sent}/{len(frame)} 字节，write 返回 {written!r}）"
                )
            sent += written
        try:
            self._writer.flush()
        except (OSError, ValueError) as exc:
            raise DAPError(f"刷新 DAP 请求 {command!r} 失败：{exc}") from exc

    def take_response(self, seq: int, *, timeout: float = 0.0) -> dict[str, Any] | None:
        """取走 ``wait=False`` 请求的响应。

        已缓存的响应优先取走（即使连接随后关闭）；没有对应响应时，读线程
        失败或连接关闭立刻抛可区分的 :class:`DAPError`，正常轮询未命中或
        等待超时返回 ``None``。原样返回响应（不检查 ``success``）：调用方
        自行判定失败原因，``success=false`` 的 message/body 都保留。
        """
        with self._condition:
            deadline = time.monotonic() + timeout
            while seq not in self._responses:
                if self._error is not None or self._closed:
                    raise self._deadline_error(f"DAP 响应 seq={seq}", timeout)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._condition.wait(remaining)
            return self._responses.pop(seq)

    def wait_event(self, event_name: str, *, timeout: float | None = None) -> dict[str, Any]:
        """等待并取走下一个名为 ``event_name`` 的事件（其余事件保留）。"""
        timeout = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                for index, event in enumerate(self._events):
                    if event.get("event") == event_name:
                        return self._events.pop(index)
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._closed or self._error is not None:
                    raise self._deadline_error(f"DAP 事件 {event_name!r}", timeout)
                self._condition.wait(remaining)

    # -- 协议助手 -------------------------------------------------------

    def initialize(self, *, adapter_id: str | None = None, **capabilities: Any) -> dict[str, Any]:
        """发 ``initialize``；``clientID`` / ``clientName`` 用构造时的 ``client_id``。"""
        arguments: dict[str, Any] = {
            "clientID": self.client_id,
            "clientName": self.client_id,
            "linesStartAt1": True,
            "columnsStartAt1": True,
            "pathFormat": "path",
            **capabilities,
        }
        if adapter_id is not None:
            arguments["adapterID"] = adapter_id
        return self.send_request("initialize", arguments)

    def launch(self, arguments: Mapping[str, Any], *, wait: bool = True) -> dict[str, Any] | int:
        return self.send_request("launch", arguments, wait=wait)

    def attach(self, arguments: Mapping[str, Any], *, wait: bool = True) -> dict[str, Any] | int:
        return self.send_request("attach", arguments, wait=wait)

    def set_breakpoints(self, source: str, breakpoints: list[Mapping[str, Any]]) -> dict[str, Any]:
        response = self.send_request(
            "setBreakpoints",
            {"source": {"path": source}, "breakpoints": [dict(bp) for bp in breakpoints]},
        )
        return response.get("body", {})

    def set_exception_breakpoints(self, filters: list[str]) -> dict[str, Any]:
        return self.send_request("setExceptionBreakpoints", {"filters": filters})

    def configuration_done(self) -> dict[str, Any]:
        return self.send_request("configurationDone")

    def continue_(self, thread_id: int) -> dict[str, Any]:
        return self.send_request("continue", {"threadId": thread_id}).get("body", {})

    def next_(self, thread_id: int) -> dict[str, Any]:
        return self.send_request("next", {"threadId": thread_id})

    def step_in(self, thread_id: int) -> dict[str, Any]:
        return self.send_request("stepIn", {"threadId": thread_id})

    def step_out(self, thread_id: int) -> dict[str, Any]:
        return self.send_request("stepOut", {"threadId": thread_id})

    def stack_trace(self, thread_id: int) -> dict[str, Any]:
        return self.send_request("stackTrace", {"threadId": thread_id}).get("body", {})

    def scopes(self, frame_id: int) -> dict[str, Any]:
        return self.send_request("scopes", {"frameId": frame_id}).get("body", {})

    def variables(self, variables_reference: int) -> dict[str, Any]:
        return self.send_request("variables", {"variablesReference": variables_reference}).get("body", {})

    def disconnect(self, *, terminate_debuggee: bool = True, timeout: float | None = None) -> dict[str, Any]:
        """发 ``disconnect``；清理路径吞掉 :class:`DAPError` / :class:`OSError`，失败返回 ``{}``。"""
        return self._disconnect(terminate_debuggee=terminate_debuggee, timeout=timeout, lock_timeout=None)

    def _disconnect(
        self,
        *,
        terminate_debuggee: bool,
        timeout: float | None,
        lock_timeout: float | None,
    ) -> dict[str, Any]:
        try:
            # wait=True 时 _send 必回 dict（int 只在 wait=False 时出现）。
            return cast(
                dict[str, Any],
                self._send(
                    "disconnect",
                    {"terminateDebuggee": terminate_debuggee},
                    timeout=timeout,
                    wait=True,
                    lock_timeout=lock_timeout,
                ),
            )
        except (DAPError, OSError):
            return {}

    def join(self, timeout: float = 2.0) -> bool:
        """等后台读线程结束；返回线程是否已结束（未 start 视为已结束）。"""
        if not self._started:
            return True
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def close(self, *, terminate_debuggee: bool = True, timeout: float = 2.0) -> None:
        """收尾：disconnect → join → 进程 terminate/kill。

        协议收尾与进程回收分开记状态：``disconnect`` 只发一次；协议阶段失败
        或阻塞都不跳过进程清理（disconnect 在 daemon 线程里发，限定时间内不
        结束就放弃）；进程确认退出后才丢弃引用，未退出则保留，下次 close 可
        继续有界重试。未 ``start()`` 时只清理进程。
        """
        try:
            self._finish_protocol(terminate_debuggee=terminate_debuggee, timeout=timeout)
        finally:
            try:
                self.join(timeout)
            finally:
                self._reap_process(timeout)

    def _finish_protocol(self, *, terminate_debuggee: bool, timeout: float) -> None:
        """有界协议收尾：disconnect 只发一次，阻塞 / 失败都不外抛。"""
        if not self._started or self._disconnect_sent:
            return
        self._disconnect_sent = True
        done = threading.Event()

        def run() -> None:
            try:
                self._disconnect(
                    terminate_debuggee=terminate_debuggee,
                    timeout=timeout,
                    lock_timeout=timeout,
                )
            except Exception as exc:  # noqa: BLE001 - 清理线程不喷栈；留给 close 调用方诊断
                self._protocol_error = exc
            finally:
                done.set()

        thread = threading.Thread(target=run, name="dap-disconnect", daemon=True)
        self._disconnect_thread = thread
        thread.start()
        done.wait(timeout)  # 超时即放弃；线程是 daemon，不会拖住解释器

    def _reap_process(self, timeout: float) -> None:
        """有界回收注入的进程：terminate → wait → kill → wait。

        确认退出才丢弃引用；仍存活时保留，下次 close 再试。
        """
        process = self._process
        if process is None:
            return
        try:
            if process.poll() is not None:
                self._process = None
                return
            for action in (process.terminate, process.kill):
                try:
                    action()
                except OSError:
                    pass
                if self._wait_process(process, timeout):
                    self._process = None
                    return
        except OSError:
            pass

    @staticmethod
    def _wait_process(process: subprocess.Popen, timeout: float) -> bool:
        """等进程退出；返回是否确认退出（超时 / OSError 都算未确认）。"""
        try:
            process.wait(timeout)
        except (subprocess.TimeoutExpired, OSError):
            return False
        return True


__all__ = ["DAPClient", "DAPError", "encode_message", "read_message"]
