"""调试会话协议基类：CDP（Chrome DevTools Protocol）客户端。

CDP 是跑在 WebSocket 上的 JSON-RPC：请求是 ``{"id", "method", "params"}``，
响应带同一个 ``id``（``result`` 或 ``error``），没有 ``id`` 的消息是事件。
本模块只实现客户端与协议层，WebSocket 传输可注入：默认工厂懒加载可选依赖
``websocket-client``（extra ``cdp``），缺依赖时抛带安装指引的 :class:`CDPError`；
测试或其它实现只需提供 ``send(str)`` / ``recv() -> str`` / ``settimeout(float)``
/ ``close()`` 四个方法。

同一连接上的调用由一个锁串行化：并发调用者排队，不会互相偷帧；每个请求的
deadline 同时覆盖写入与等待响应，等待期间到达的事件入队、不丢。
"""

from __future__ import annotations

import importlib
import json
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

from ..errors import ProtocolFailure


class CDPError(RuntimeError, ProtocolFailure):
    """传输发来垃圾数据、请求失败，或连接失去响应。"""


#: 单条 CDP 消息的上限（字符）：超长即中止，不无界解析（G08）。
MAX_MESSAGE_CHARS = 16 * 1024 * 1024
#: 事件队列上限：等待期间到达的事件入队，超过上限丢最旧的（环形，G08）。
MAX_EVENTS = 1000


class CDPTransport(Protocol):
    """CDP 客户端的传输契约（WebSocket 连接或测试替身）。

    ``recv()`` 的失败约定：``TimeoutError`` 表示读超时，``OSError`` 表示连接
    失败或关闭，返回空字符串表示对端正常关闭；其它异常按连接失败上报。
    """

    def send(self, payload: str) -> None: ...

    def recv(self) -> str: ...

    def settimeout(self, timeout: float) -> None: ...

    def close(self) -> None: ...


TransportFactory = Callable[[str, float], CDPTransport]


def _import_websocket() -> Any:
    """懒加载可选依赖 websocket-client；缺失时给出安装指引。"""
    try:
        return importlib.import_module("websocket")
    except ImportError:
        raise CDPError(
            "缺少可选依赖 websocket-client：pip install \"loop-graph-core[cdp]\""
            "（或 pip install websocket-client>=1.6）"
        ) from None


class _WebSocketTransport:
    """websocket-client 连接的薄适配层。

    把 websocket-client 自己的异常类型归一成协议层认识的 ``TimeoutError`` /
    ``OSError``，:class:`CDPClient` 因此不依赖具体 WebSocket 实现。
    """

    def __init__(self, connection: Any, websocket: Any) -> None:
        self._connection = connection
        self._websocket = websocket

    def _translate(self, exc: BaseException) -> BaseException:
        if isinstance(exc, self._websocket.WebSocketTimeoutException):
            return TimeoutError(str(exc))
        if isinstance(exc, (OSError, self._websocket.WebSocketException)):
            return OSError(str(exc))
        return exc

    def send(self, payload: str) -> None:
        try:
            self._connection.send(payload)
        except Exception as exc:  # 归一后重抛，未知异常原样上抛
            translated = self._translate(exc)
            if translated is exc:
                raise
            raise translated from exc

    def recv(self) -> str:
        """收一条消息：默认传输在返回前就执行大小上限（M5）。

        注意底层库按帧整体读入，真正的「读入前拒绝」需要换传输实现；这里保证超限消息
        不会进入协议层解析，也不会被塞进事件队列。
        """
        try:
            message = self._connection.recv()
        except Exception as exc:  # 同上
            translated = self._translate(exc)
            if translated is exc:
                raise
            raise translated from exc
        if isinstance(message, (str, bytes)) and len(message) > MAX_MESSAGE_CHARS:
            raise CDPError(f"CDP 消息超过上限：{len(message)} > {MAX_MESSAGE_CHARS} 字符")
        return message

    def settimeout(self, timeout: float) -> None:
        self._connection.settimeout(timeout)

    def close(self) -> None:
        try:
            self._connection.close()
        except Exception as exc:  # 归一后重抛；客户端只吞 OSError
            translated = self._translate(exc)
            if translated is exc:
                raise
            raise translated from exc


def _open_websocket(ws_url: str, timeout: float) -> CDPTransport:
    """默认传输工厂：用 websocket-client 建立连接（懒加载，缺依赖时报 CDPError）。"""
    websocket = _import_websocket()
    try:
        connection = websocket.create_connection(ws_url, timeout=timeout)
    except (OSError, websocket.WebSocketException) as exc:
        raise CDPError(f"无法连接 CDP 端点 {ws_url!r}：{exc}") from exc
    return _WebSocketTransport(connection, websocket)


def _looks_truncated(text: str, exc: json.JSONDecodeError) -> bool:
    """解析失败是否像「半截帧」：以 JSON 结构开头，且错误停在文本末尾。

    只是启发式：字符串未闭合，或解析器在输入结束处报错（缺右括号 / 缺分隔符），
    都说明消息可能是被截断的；像 ``{bad}`` 这类完整但非法的文本仍归普通非 JSON。
    """
    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return False
    return "Unterminated string" in exc.msg or exc.pos >= len(text.rstrip())


def _decode(raw: Any, what: str) -> dict[str, Any]:
    """把传输收到的文本解成 JSON 对象；失败一律抛可区分的 :class:`CDPError`。"""
    if raw is None or raw == "" or raw == b"":
        raise CDPError(f"等待 {what} 时 CDP 连接已关闭（传输返回空消息）")
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CDPError(f"CDP 消息不是合法 UTF-8：{exc}") from exc
    elif isinstance(raw, str):
        text = raw
    else:
        raise CDPError(f"CDP 传输返回了非文本消息：{raw!r}")
    try:
        message = json.loads(text)
    except json.JSONDecodeError as exc:
        if _looks_truncated(text, exc):
            raise CDPError(f"CDP 消息像是半截帧（JSON 未闭合）：{exc}") from exc
        raise CDPError(f"CDP 消息不是合法 JSON：{exc}") from exc
    if not isinstance(message, dict):
        raise CDPError(f"CDP 消息不是 JSON 对象：{message!r}")
    return message


def _is_response_to(message: Mapping[str, Any], seq: int) -> bool:
    """``id`` 是否就是 ``seq``（排除 bool：Python 里 ``True == 1``）。"""
    message_id = message.get("id")
    return isinstance(message_id, int) and not isinstance(message_id, bool) and message_id == seq


def _remaining(deadline: float, timeout: float, now: float | None = None) -> float:
    """deadline 的剩余预算：非负，且不超过本次请求的名义 ``timeout``。

    ``deadline = monotonic() + timeout`` 再相减会有浮点误差（可能略大于名义
    值），直接用会让传给工厂 / ``settimeout`` 的预算超出本次请求的承诺；
    钳制后语义正确。``now`` 可注入（缺省 ``time.monotonic()``）：测试用可控
    时钟模拟耗时，不必真实睡眠。
    """
    current = time.monotonic() if now is None else now
    return max(0.0, min(deadline - current, timeout))


class CDPClient:
    """同步 CDP 客户端：请求按 id 关联，事件入队留给 :meth:`wait_event`。

    首次使用时才建立连接；``transport_factory`` 可注入测试替身，缺省用
    websocket-client。同一连接上的 ``send`` / ``wait_event`` 由一把锁串行，
    :meth:`close` 幂等、有界（不等阻塞中的 I/O），并吞掉 ``OSError``。
    ``clock`` 可注入单调时钟（缺省 ``time.monotonic``）：测试用可控时钟模拟
    耗时，避免真实睡眠与 deadline 竞争。
    """

    def __init__(
        self,
        ws_url: str,
        *,
        transport_factory: TransportFactory | None = None,
        timeout: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ws_url = ws_url
        self.timeout = timeout
        # 单调时钟可注入：测试用可控时钟模拟耗时，避免真实睡眠与 deadline 竞争。
        self._clock = clock
        self._transport_factory = transport_factory
        self._transport: CDPTransport | None = None
        self._seq = 0
        self._events: list[dict[str, Any]] = []
        # 整个连接一把 I/O 锁：同一时刻只有一个请求在写/等，响应与事件不会串。
        self._lock = threading.Lock()
        # close 用小锁：不排在阻塞的 I/O 后面，close 才是「有界」的。
        self._state_lock = threading.Lock()
        self._closed = False

    # -- 连接生命周期 ---------------------------------------------------

    def _acquire(self, deadline: float, timeout: float, what: str) -> None:
        """在 deadline 内取 I/O 锁；预算耗尽或被长请求占着就立刻 CDPError。"""
        remaining = _remaining(deadline, timeout, self._clock())
        if remaining <= 0:
            raise CDPError(f"等待 {what} 超时（{timeout:g}s），还没轮到本请求")
        if not self._lock.acquire(timeout=remaining):
            raise CDPError(f"等待 {what} 超时（{timeout:g}s），连接被其它请求占用")

    def _ensure_transport(self, deadline: float, timeout: float) -> CDPTransport:
        """取连接，第一次调用时建立；建连与发布都用同一剩余预算。

        已建好的连接在 ``_state_lock`` 内返回；新建的连接在 ``_state_lock`` 内
        复检并发布，因此与 :meth:`close` 不会交错出「已关闭却继续用」的连接。
        """
        with self._state_lock:
            if self._transport is not None:
                return self._transport
            if self._closed:
                raise CDPError("CDP 连接已关闭")
        remaining = _remaining(deadline, timeout, self._clock())
        if remaining <= 0:
            raise CDPError(f"等待 CDP 连接超时（{timeout:g}s）")
        factory = self._transport_factory or _open_websocket
        try:
            transport = factory(self.ws_url, remaining)
        except CDPError:
            raise
        except OSError as exc:
            raise CDPError(f"无法连接 CDP 端点 {self.ws_url!r}：{exc}") from exc
        with self._state_lock:
            if not self._closed:
                self._transport = transport
                return transport
        # 建连期间被 close：锁外有界收掉新连接，请求拒绝。
        self._close_transport(transport, _remaining(deadline, timeout, self._clock()))
        raise CDPError("CDP 连接已关闭")

    def _require_transport(self) -> CDPTransport:
        transport = self._transport
        if transport is None:
            raise CDPError("CDP 连接已关闭" if self._closed else "CDP 连接未建立")
        return transport

    def _close_transport(self, transport: CDPTransport, timeout: float) -> BaseException | None:
        """有界关闭一个传输：daemon 线程里 close，最多等 ``timeout`` 秒。

        ``OSError`` 按契约吞掉；等待内完成时返回其它关闭异常，超时返回
        ``None``（关闭线程是 daemon，不会拖住解释器）。
        """
        done = threading.Event()
        errors: list[BaseException] = []

        def run() -> None:
            try:
                transport.close()
            except BaseException as exc:  # noqa: BLE001 - 交给调用方按契约处理
                errors.append(exc)
            finally:
                done.set()

        threading.Thread(target=run, name="cdp-close", daemon=True).start()
        if not done.wait(max(0.0, timeout)):
            return None
        if errors and not isinstance(errors[0], OSError):
            return errors[0]
        return None

    def close(self, *, timeout: float = 2.0) -> None:
        """关闭连接：幂等、有界，并吞掉 ``OSError``。

        关闭动作在 daemon 线程里执行并最多等 ``timeout`` 秒：底层 close 卡死
        时调用方也能返回；关闭后不再接受新请求，重复调用不会再次关闭。
        """
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            transport, self._transport = self._transport, None
        if transport is None:
            return
        error = self._close_transport(transport, timeout)
        if error is not None:
            raise error

    # -- 传输 / 解码 ----------------------------------------------------

    def _recv_message(self, deadline: float, what: str, timeout: float) -> dict[str, Any]:
        """在 deadline 内收一条 JSON 对象消息；超时 / 关闭 / 垃圾数据分别报错。"""
        transport = self._require_transport()
        remaining = _remaining(deadline, timeout, self._clock())
        if remaining <= 0:
            raise CDPError(f"等待 {what} 超时（{timeout:g}s）")
        try:
            transport.settimeout(remaining)
            raw = transport.recv()
        except TimeoutError:
            raise CDPError(f"等待 {what} 超时（{timeout:g}s）") from None
        except OSError as exc:
            raise CDPError(f"等待 {what} 时 CDP 连接已关闭：{exc}") from exc
        except Exception as exc:  # 传输是任意实现：统一归为 CDPError 并保留原因
            raise CDPError(f"等待 {what} 时 CDP 传输失败：{exc!r}") from exc
        if len(raw) > MAX_MESSAGE_CHARS:
            # G08：单条消息上限即中止，不无界解析。
            raise CDPError(f"{what} 的消息超过上限：{len(raw)} > {MAX_MESSAGE_CHARS} 字符")
        return _decode(raw, what)

    def _write(
        self,
        transport: CDPTransport,
        payload: str,
        method: str,
        deadline: float,
        timeout: float,
    ) -> None:
        """写入一条请求；同一 deadline 通过 ``settimeout`` 也约束阻塞写。"""
        remaining = _remaining(deadline, timeout, self._clock())
        if remaining <= 0:
            raise CDPError(f"发送 CDP 请求 {method!r} 超时（{timeout:g}s）")
        try:
            transport.settimeout(remaining)
            transport.send(payload)
        except TimeoutError:
            raise CDPError(f"发送 CDP 请求 {method!r} 超时（{timeout:g}s）") from None
        except OSError as exc:
            raise CDPError(f"发送 CDP 请求 {method!r} 失败（CDP 连接已关闭？）：{exc}") from exc
        except Exception as exc:  # 同上
            raise CDPError(f"发送 CDP 请求 {method!r} 时 CDP 传输失败：{exc!r}") from exc

    @staticmethod
    def _encode_request(seq: int, method: str, params: Mapping[str, Any] | None) -> str:
        message: dict[str, Any] = {
            "id": seq,
            "method": method,
            "params": dict(params) if params else {},
        }
        try:
            return json.dumps(message, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise CDPError(f"CDP 请求 {method!r} 的参数不是合法 JSON：{exc}") from exc

    # -- 请求 / 响应 ----------------------------------------------------

    def send(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """发一条 CDP 请求并等它的响应。

        返回响应里的 ``result`` 对象（缺失或不是对象时 ``{}``）；响应带
        ``error`` 时抛含方法名的 :class:`CDPError`。deadline 同时覆盖写入与
        等待响应；等待期间收到的事件入队，不丢。迟到的响应（对应已超时的
        请求）没有等待者，直接忽略。
        """
        timeout = self.timeout if timeout is None else timeout
        deadline = self._clock() + timeout
        self._acquire(deadline, timeout, f"CDP 请求 {method!r} 的连接锁")
        try:
            transport = self._ensure_transport(deadline, timeout)
            self._seq += 1
            seq = self._seq
            payload = self._encode_request(seq, method, params)
            self._write(transport, payload, method, deadline, timeout)
            while True:
                message = self._recv_message(deadline, f"CDP 请求 {method!r} 的响应", timeout)
                if _is_response_to(message, seq):
                    if "error" in message:
                        raise CDPError(f"CDP 请求 {method!r} 失败：{message['error']}")
                    result = message.get("result")
                    return result if isinstance(result, dict) else {}
                if "method" in message:
                    self._enqueue_event(message)
        finally:
            self._lock.release()

    # -- 事件 -----------------------------------------------------------

    def wait_event(
        self,
        method: str | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """等待并取走一个事件；``method`` 给定时只匹配该事件名。

        等待期间收到的其它事件保留在队列里；``method=None`` 按到达顺序取。
        """
        timeout = self.timeout if timeout is None else timeout
        deadline = self._clock() + timeout
        what = "任意 CDP 事件" if method is None else f"CDP 事件 {method!r}"
        self._acquire(deadline, timeout, f"{what} 的连接锁")
        try:
            self._ensure_transport(deadline, timeout)
            while True:
                event = self._pop_event(method)
                if event is not None:
                    return event
                message = self._recv_message(deadline, what, timeout)
                if "method" in message:
                    self._enqueue_event(message)
                # 没有 method 的只有迟到的响应：没有等待者，丢弃。
        finally:
            self._lock.release()

    def _enqueue_event(self, message: dict[str, Any]) -> None:
        """事件入队（在 I/O 锁内调用）：超过 ``MAX_EVENTS`` 丢最旧的，队列有界（G08）。"""
        self._events.append(message)
        if len(self._events) > MAX_EVENTS:
            del self._events[0]

    def pop_event(self, method: str | None = None) -> dict[str, Any] | None:
        """不阻塞地取走一个已收到的事件；没有则返回 ``None``。"""
        with self._lock:
            return self._pop_event(method)

    def _pop_event(self, method: str | None) -> dict[str, Any] | None:
        for index, event in enumerate(self._events):
            if method is None or event.get("method") == method:
                return self._events.pop(index)
        return None


__all__ = ["CDPClient", "CDPError", "CDPTransport", "TransportFactory"]
