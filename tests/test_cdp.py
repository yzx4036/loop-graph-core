"""debug.cdp：fake transport 全协议路径、错误模型、并发串行与真实 inspector 冒烟。

阻塞 / 超时 / 关闭类用例一律经 :func:`run_bounded` 执行：硬上限独立于被测
deadline，回归成无限等待时测试会在固定上限内失败，而不是挂死整个 pytest。
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque

import pytest
from skip_reasons import MISSING_NODE, MISSING_WEBSOCKET

from loop_graph_core.debug import CDPClient, CDPError

# 预算断言只留浮点误差级别的容差：deadline 加减的舍入误差约 1e-14，
# 而「误用固定 self.timeout」这类回归至少差一个数量级（如 10 vs 0.05）。
BUDGET_EPS = 1e-6

# --- 测试基础设施 --------------------------------------------------------------


def run_bounded(fn, *, limit: float = 10.0):
    """在 daemon 线程里跑 ``fn``；硬上限内没返回就让测试失败（同 tests/test_dap.py）。"""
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


class FakeTransport:
    """可脚本化的传输替身：消息从队列取，队列空时按 settimeout 阻塞。

    行为对齐 :class:`loop_graph_core.debug.cdp.CDPTransport` 的失败约定：
    读超时抛 ``TimeoutError``、关闭后抛 ``OSError``、关闭期间唤醒阻塞的 recv。
    """

    def __init__(self, incoming=()):
        self.sent: list[str] = []
        self.timeouts: list[float] = []
        self.close_calls = 0
        self.send_error: BaseException | None = None
        self.recv_error: BaseException | None = None
        self.recv_entered = threading.Event()
        self._incoming = deque(incoming)
        self._condition = threading.Condition()
        self._timeout: float | None = None
        self._closed = False

    def send(self, payload: str) -> None:
        if self.send_error is not None:
            raise self.send_error
        with self._condition:
            self.sent.append(payload)

    def recv(self) -> str:
        with self._condition:
            self.recv_entered.set()
            if self.recv_error is not None:
                raise self.recv_error
            deadline = None if self._timeout is None else time.monotonic() + self._timeout
            while not self._incoming:
                if self._closed:
                    raise OSError("fake transport 已关闭")
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise TimeoutError("fake transport 读超时")
                self._condition.wait(remaining)
            return self._incoming.popleft()

    def settimeout(self, timeout: float) -> None:
        self.timeouts.append(timeout)
        self._timeout = timeout

    def close(self) -> None:
        with self._condition:
            self.close_calls += 1
            self._closed = True
            self._condition.notify_all()

    def push(self, raw) -> None:
        with self._condition:
            self._incoming.append(raw)
            self._condition.notify_all()


class EchoTransport(FakeTransport):
    """每次 send 立即把对应响应压回队列，模拟有求必应的 target。"""

    def send(self, payload: str) -> None:
        super().send(payload)
        message = json.loads(payload)
        self.push(json.dumps({"id": message["id"], "result": {"echo": message["id"]}}))


class GatedRecvTransport(FakeTransport):
    """recv 卡在 Event 上（无视 settimeout）：用来长时间占住 I/O 锁。"""

    def __init__(self):
        super().__init__()
        self.release_recv = threading.Event()

    def recv(self) -> str:
        self.recv_entered.set()
        self.release_recv.wait(30.0)
        raise OSError("gated recv released")


class GatedSendTransport(FakeTransport):
    """写卡在 Event 上，最多等 settimeout 给定的预算（像真实 socket 写）。"""

    def __init__(self):
        super().__init__()
        self.release_send = threading.Event()
        self.write_entered = threading.Event()

    def send(self, payload: str) -> None:
        self.write_entered.set()
        if not self.release_send.wait(self._timeout):
            raise TimeoutError("fake transport 写超时")
        super().send(payload)


class _FakeClock:
    """可控单调时钟：测试显式推进，模拟写入耗时而不真实睡眠。"""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _ConsumingSendTransport(FakeTransport):
    """send 推进假时钟（模拟写入耗时），recv 立即报读超时。"""

    def __init__(self, clock: _FakeClock, consumed: float) -> None:
        super().__init__()
        self._clock = clock
        self._consumed = consumed

    def send(self, payload: str) -> None:
        self._clock.advance(self._consumed)
        super().send(payload)

    def recv(self) -> str:
        raise TimeoutError("模拟读超时")


class SerializationProbe(FakeTransport):
    """recv 里留阻塞窗口；第二个请求若在窗口内写入，说明没有串行化。"""

    def __init__(self, hold: float = 0.2):
        super().__init__()
        self.hold = hold
        self.overlaps: list[str] = []
        self._active_recv = 0
        self._guard = threading.Lock()

    def send(self, payload: str) -> None:
        with self._guard:
            if self._active_recv:
                self.overlaps.append(payload)
        super().send(payload)
        message = json.loads(payload)
        self.push(json.dumps({"id": message["id"], "result": {"echo": message["id"]}}))

    def recv(self) -> str:
        with self._guard:
            self._active_recv += 1
        try:
            time.sleep(self.hold)
            return super().recv()
        finally:
            with self._guard:
                self._active_recv -= 1


def make_client(
    transport,
    *,
    timeout: float = 5.0,
    url: str = "ws://fake.test/ws",
    clock: _FakeClock | None = None,
) -> CDPClient:
    extra = {} if clock is None else {"clock": clock}
    return CDPClient(
        url, transport_factory=lambda ws_url, seconds: transport, timeout=timeout, **extra
    )


def event(method: str, params: dict | None = None) -> str:
    message = {"method": method}
    if params is not None:
        message["params"] = params
    return json.dumps(message)


# --- 传输注入 ------------------------------------------------------------------


def test_transport_factory_receives_url_and_timeout():
    transport = FakeTransport([json.dumps({"id": 1, "result": {}})])
    calls: list[tuple[str, float]] = []

    def factory(url, timeout):
        calls.append((url, timeout))
        return transport

    client = CDPClient("ws://example.test/devtools", transport_factory=factory, timeout=3.5)
    assert calls == []  # 懒连接：首次使用才建
    client.send("Runtime.enable")
    assert len(calls) == 1
    url, budget = calls[0]
    assert url == "ws://example.test/devtools"
    assert 0 < budget <= 3.5 + BUDGET_EPS  # 建连用的是本次剩余预算，不是固定的 self.timeout


def test_transport_factory_oserror_is_wrapped():
    def factory(url, timeout):
        raise OSError("connection refused")

    with pytest.raises(CDPError, match="无法连接"):
        CDPClient("ws://x", transport_factory=factory).send("Runtime.enable")


def test_factory_failure_is_retried_on_next_call():
    transport = FakeTransport([json.dumps({"id": 1, "result": {}})])
    calls: list[str] = []

    def factory(url, timeout):
        calls.append(url)
        if len(calls) == 1:
            raise OSError("transient")
        return transport

    client = CDPClient("ws://x", transport_factory=factory)
    with pytest.raises(CDPError, match="无法连接"):
        client.send("Runtime.enable")
    assert client.send("Runtime.enable") == {}
    assert len(calls) == 2


def test_injected_transport_needs_no_websocket_dependency(monkeypatch):
    monkeypatch.setitem(sys.modules, "websocket", None)
    transport = FakeTransport([json.dumps({"id": 1, "result": {"ok": True}})])
    assert make_client(transport).send("Runtime.enable") == {"ok": True}


def test_missing_websocket_dependency_raises_with_install_guidance(monkeypatch):
    monkeypatch.setitem(sys.modules, "websocket", None)
    with pytest.raises(CDPError, match=r"websocket-client"):
        CDPClient("ws://127.0.0.1:1").send("Runtime.enable")


@pytest.mark.required("cdp")
def test_default_factory_reports_unreachable_endpoint():
    pytest.importorskip("websocket", reason=MISSING_WEBSOCKET)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    with pytest.raises(CDPError, match="无法连接"):
        CDPClient(f"ws://127.0.0.1:{port}", timeout=1.0).send("Runtime.enable")


# --- 请求 / 响应 ---------------------------------------------------------------


def test_send_returns_result_and_increments_id():
    transport = FakeTransport(
        [
            json.dumps({"id": 1, "result": {"value": 2}}),
            json.dumps({"id": 2, "result": {}}),
        ]
    )
    client = make_client(transport)
    assert client.send("Runtime.evaluate", {"expression": "1 + 1"}) == {"value": 2}
    assert client.send("Debugger.enable") == {}
    first, second = (json.loads(raw) for raw in transport.sent)
    assert first == {"id": 1, "method": "Runtime.evaluate", "params": {"expression": "1 + 1"}}
    assert second == {"id": 2, "method": "Debugger.enable", "params": {}}


def test_response_without_result_returns_empty_dict():
    transport = FakeTransport([json.dumps({"id": 1})])
    assert make_client(transport).send("Runtime.enable") == {}


def test_error_response_raises_with_method_and_detail():
    transport = FakeTransport(
        [json.dumps({"id": 1, "error": {"code": -32601, "message": "method not found"}})]
    )
    with pytest.raises(CDPError, match="Runtime.missing") as info:
        make_client(transport).send("Runtime.missing")
    assert "method not found" in str(info.value)


def test_event_arriving_during_send_is_queued():
    transport = FakeTransport(
        [
            event("Debugger.scriptParsed", {"scriptId": "1"}),
            json.dumps({"id": 1, "result": {"ok": True}}),
        ]
    )
    client = make_client(transport)
    assert client.send("Debugger.enable") == {"ok": True}
    assert client.pop_event("Debugger.scriptParsed")["params"] == {"scriptId": "1"}
    assert client.pop_event() is None


def test_multibyte_text_roundtrip():
    transport = FakeTransport(
        [json.dumps({"id": 1, "result": {"值": "中文"}}, ensure_ascii=False)]
    )
    client = make_client(transport)
    assert client.send("测试.方法", {"文本": "断点已命中"}) == {"值": "中文"}
    sent = json.loads(transport.sent[0])
    assert sent["method"] == "测试.方法"
    assert sent["params"] == {"文本": "断点已命中"}


# --- 超时 / 关闭 / 垃圾数据 ------------------------------------------------------


def test_send_timeout_is_reported():
    transport = FakeTransport()
    client = make_client(transport, timeout=0.05)
    with pytest.raises(CDPError, match="超时"):
        run_bounded(lambda: client.send("Debugger.enable"))
    # deadline 同时约束写与读：每次 I/O 前都 settimeout(remaining)。
    assert transport.timeouts
    assert all(0 < value <= 0.05 + BUDGET_EPS for value in transport.timeouts)


# --- deadline 预算：锁 / 建连 / 写 / 收共用（M6） ---------------------------------


def test_lock_wait_uses_request_budget():
    transport = GatedRecvTransport()
    client = make_client(transport, timeout=30.0)
    errors: list[BaseException] = []

    def holder():
        try:
            client.send("Runtime.enable")
        except BaseException as exc:  # noqa: BLE001 - 汇总到主线程断言
            errors.append(exc)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    try:
        assert transport.recv_entered.wait(5.0), "占锁线程没有进入 recv"
        with pytest.raises(CDPError, match="占用"):
            # watchdog 5s 独立于 0.05s 预算：若取锁忽略预算（要等 30s 的 recv），这里会失败。
            run_bounded(lambda: client.send("Debugger.enable", timeout=0.05), limit=5.0)
        assert len(transport.sent) == 1  # 第二个请求没有写入
    finally:
        transport.release_recv.set()
        thread.join(5.0)
    assert not thread.is_alive()
    assert errors and isinstance(errors[0], CDPError)


def test_wait_event_lock_wait_uses_budget():
    transport = GatedRecvTransport()
    client = make_client(transport, timeout=30.0)
    errors: list[BaseException] = []

    def holder():
        try:
            client.send("Runtime.enable")
        except BaseException as exc:  # noqa: BLE001 - 汇总到主线程断言
            errors.append(exc)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    try:
        assert transport.recv_entered.wait(5.0), "占锁线程没有进入 recv"
        with pytest.raises(CDPError, match="占用"):
            run_bounded(lambda: client.wait_event("Debugger.paused", timeout=0.05))
        assert len(transport.sent) == 1
    finally:
        transport.release_recv.set()
        thread.join(5.0)
    assert not thread.is_alive()
    assert errors and isinstance(errors[0], CDPError)


def test_factory_timeout_uses_remaining_budget():
    transport = FakeTransport([json.dumps({"id": 1, "result": {}})])
    calls: list[float] = []

    def factory(url, timeout):
        calls.append(timeout)
        return transport

    client = CDPClient("ws://x", transport_factory=factory, timeout=10.0)
    client.send("Runtime.enable", timeout=0.05)
    assert calls and 0 < calls[0] <= 0.05 + BUDGET_EPS  # 本次预算，不是固定的 self.timeout


def test_remaining_budget_is_clamped_to_nominal_timeout():
    from loop_graph_core.debug.cdp import _remaining  # 白盒：钳制是纯函数

    # deadline 远在未来时，预算也不得超过本次名义 timeout
    assert _remaining(time.monotonic() + 1.0, 0.05) == 0.05
    # deadline 已过：非负
    assert _remaining(time.monotonic() - 1.0, 0.05) == 0.0


def test_transport_timeout_error_maps_to_timeout():
    transport = FakeTransport()
    transport.recv_error = TimeoutError("read timed out")
    with pytest.raises(CDPError, match="超时"):
        make_client(transport, timeout=1.0).send("Runtime.enable")


def test_transport_oserror_maps_to_closed():
    transport = FakeTransport()
    transport.recv_error = OSError("broken pipe")
    with pytest.raises(CDPError, match="连接已关闭"):
        make_client(transport).send("Runtime.enable")


def test_empty_message_means_connection_closed():
    transport = FakeTransport([""])
    with pytest.raises(CDPError, match="连接已关闭"):
        make_client(transport).send("Runtime.enable")


def test_write_failure_maps_to_cdp_error():
    transport = FakeTransport()
    transport.send_error = OSError("socket gone")
    with pytest.raises(CDPError, match="发送 CDP 请求"):
        make_client(transport).send("Runtime.enable")


@pytest.mark.parametrize(
    ("raw", "pattern"),
    [
        ('{"id": 1, "res', "半截帧"),  # 未闭合的 JSON 对象
        ("[1, 2", "半截帧"),  # 未闭合的 JSON 数组
        ("not json", "不是合法 JSON"),  # 普通非 JSON：不能冒充半截帧
        ("[]", "不是 JSON 对象"),
        ("123", "不是 JSON 对象"),
        (b"\xff\xfe", "UTF-8"),
        ({"id": 1}, "非文本"),
    ],
)
def test_malformed_payloads_are_distinguishable(raw, pattern):
    transport = FakeTransport([raw])
    with pytest.raises(CDPError, match=pattern):
        make_client(transport).send("Runtime.enable")


def _payload_error(raw) -> str:
    transport = FakeTransport([raw])
    with pytest.raises(CDPError) as info:
        make_client(transport).send("Runtime.enable")
    return str(info.value)


def test_half_frames_are_distinguished_from_plain_non_json():
    half_frame = _payload_error('{"id": 1, "res')
    plain = _payload_error("not json")
    array = _payload_error("[]")
    empty = _payload_error("")
    assert "半截帧" in half_frame
    assert "不是合法 JSON" in plain
    assert "半截帧" not in plain  # 普通非 JSON 不能匹配半截帧诊断
    assert "不是 JSON 对象" in array
    assert "连接已关闭" in empty
    assert len({half_frame, plain, array, empty}) == 4  # 四类相互区分


def test_stale_response_after_timeout_is_ignored():
    transport = FakeTransport()
    client = make_client(transport, timeout=0.05)
    with pytest.raises(CDPError, match="超时"):
        client.send("slow")
    transport.push(json.dumps({"id": 1, "result": {"late": True}}))
    transport.push(json.dumps({"id": 2, "result": {"fresh": True}}))
    assert client.send("next") == {"fresh": True}


def test_send_after_close_raises():
    transport = FakeTransport()
    client = make_client(transport)
    client.close()
    with pytest.raises(CDPError, match="连接已关闭"):
        client.send("Runtime.enable")
    assert transport.sent == []


def test_close_is_idempotent_and_swallows_oserror():
    class ExplodingClose(FakeTransport):
        def close(self):
            self.close_calls += 1
            raise OSError("close 失败")

    transport = ExplodingClose([json.dumps({"id": 1, "result": {}})])
    client = make_client(transport)
    client.send("Runtime.enable")
    client.close()
    client.close()
    assert transport.close_calls == 1


def test_close_before_connect_skips_factory():
    calls: list[str] = []

    def factory(url, timeout):
        calls.append(url)
        return FakeTransport()

    client = CDPClient("ws://x", transport_factory=factory)
    client.close()
    client.close()
    assert calls == []


def test_close_is_bounded_while_recv_blocked():
    transport = FakeTransport()
    client = make_client(transport, timeout=30.0)
    errors: list[BaseException] = []

    def worker():
        try:
            client.send("Debugger.enable")
        except BaseException as exc:  # noqa: BLE001 - 汇总到主线程断言
            errors.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert transport.recv_entered.wait(5.0), "发送线程没有进入 recv"
    # watchdog 5s 独立于 recv 的 30s：close 若排在 recv 后面就会在 5s 内失败。
    run_bounded(lambda: client.close(), limit=5.0)
    thread.join(5.0)
    assert not thread.is_alive()
    assert errors and isinstance(errors[0], CDPError)
    assert "连接已关闭" in str(errors[0])
    assert transport.close_calls == 1


# --- close 的有界收尾（M7） -----------------------------------------------------


class BlockingCloseTransport(FakeTransport):
    """close 卡在 Event 上：验证 close() 有界、且不会重复关闭。"""

    def __init__(self):
        super().__init__()
        self.close_release = threading.Event()
        self.close_entered = threading.Event()

    def close(self) -> None:
        self.close_calls += 1
        self.close_entered.set()
        self.close_release.wait(30.0)


def test_close_is_bounded_when_transport_close_blocks():
    transport = BlockingCloseTransport()
    transport.push(json.dumps({"id": 1, "result": {}}))
    client = make_client(transport)
    client.send("Runtime.enable")
    try:
        run_bounded(lambda: client.close(timeout=0.1), limit=5.0)
        assert transport.close_entered.wait(5.0)
        client.close(timeout=0.1)  # 幂等：不重复关闭
        assert transport.close_calls == 1
    finally:
        transport.close_release.set()
    with pytest.raises(CDPError, match="连接已关闭"):  # 关闭后不再接受请求
        client.send("Runtime.enable")


# --- close 与建连 / 发布交错（M8） ----------------------------------------------


class _ObservedLock:
    """包装真锁：记录 acquire 尝试，用事件证明等待者确实来过（不靠睡眠窗口）。"""

    def __init__(self):
        self._lock = threading.Lock()
        self.attempted = threading.Event()

    def acquire(self, blocking=True, timeout=-1):
        self.attempted.set()
        return self._lock.acquire(blocking, timeout)

    def release(self):
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc_info):
        self.release()


def test_transport_publication_waits_for_state_lock():
    transport = FakeTransport([json.dumps({"id": 1, "result": {}})])
    factory_entered = threading.Event()
    factory_release = threading.Event()

    def factory(url, timeout):
        factory_entered.set()
        factory_release.wait(5.0)
        return transport

    client = CDPClient("ws://x", transport_factory=factory)
    state_lock = _ObservedLock()
    client._state_lock = state_lock  # 白盒：观测发布时的取锁尝试
    errors: list[BaseException] = []

    def worker():
        try:
            client.send("Runtime.enable")
        except BaseException as exc:  # noqa: BLE001 - 汇总到主线程断言
            errors.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    held = False
    try:
        assert factory_entered.wait(5.0)
        state_lock.acquire()  # 在「建连完成、发布之前」卡住状态锁
        held = True
        state_lock.attempted.clear()
        factory_release.set()
        # 建连已完成，但发布必须等 _state_lock：工作线程确实尝试过取锁（事件），
        # 且请求没有先写出去。
        assert state_lock.attempted.wait(5.0), "工作线程没有尝试发布连接"
        assert transport.sent == []
        assert not transport.recv_entered.is_set()
    finally:
        if held:
            state_lock.release()
        factory_release.set()
    thread.join(5.0)
    assert not thread.is_alive()
    assert errors == []
    assert len(transport.sent) == 1


def test_close_during_connect_closes_new_transport_once():
    transport = FakeTransport()
    factory_entered = threading.Event()
    factory_release = threading.Event()

    def factory(url, timeout):
        factory_entered.set()
        factory_release.wait(5.0)
        return transport

    client = CDPClient("ws://x", transport_factory=factory)
    errors: list[BaseException] = []

    def worker():
        try:
            client.send("Runtime.enable")
        except BaseException as exc:  # noqa: BLE001 - 汇总到主线程断言
            errors.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    try:
        assert factory_entered.wait(5.0)
        run_bounded(lambda: client.close(timeout=0.1), limit=5.0)  # close 与建连交错
    finally:
        factory_release.set()
    thread.join(5.0)
    assert not thread.is_alive()
    assert transport.close_calls == 1  # 建连期间被关：新连接收掉且只关一次
    assert transport.sent == []  # 没有请求写入
    assert client._transport is None
    assert errors and isinstance(errors[0], CDPError)
    assert "连接已关闭" in str(errors[0])


# --- 事件 ----------------------------------------------------------------------


def test_wait_event_filters_and_consumes():
    transport = FakeTransport(
        [
            event("Debugger.paused", {"reason": "breakpoint"}),
            event("Debugger.scriptParsed", {"scriptId": "1"}),
            event("Debugger.paused", {"reason": "step"}),
        ]
    )
    client = make_client(transport)
    assert client.wait_event("Debugger.paused")["params"] == {"reason": "breakpoint"}
    assert client.wait_event()["method"] == "Debugger.scriptParsed"  # method=None：按到达顺序
    assert client.wait_event("Debugger.paused")["params"] == {"reason": "step"}
    assert client.pop_event("Debugger.paused") is None  # 取走即删除


def test_wait_event_keeps_other_events():
    transport = FakeTransport(
        [
            event("Runtime.consoleAPICalled", {"n": 1}),
            event("Debugger.paused", {"reason": "breakpoint"}),
            event("Runtime.consoleAPICalled", {"n": 2}),
        ]
    )
    client = make_client(transport)
    assert client.wait_event("Debugger.paused")["params"] == {"reason": "breakpoint"}
    assert client.pop_event("Runtime.consoleAPICalled")["params"] == {"n": 1}
    assert client.pop_event("Runtime.consoleAPICalled") is None  # 第三条还没被读取：pop 不触发 I/O
    assert client.wait_event("Runtime.consoleAPICalled")["params"] == {"n": 2}


def test_wait_event_ignores_late_response():
    transport = FakeTransport(
        [
            json.dumps({"id": 7, "result": {"late": True}}),
            event("Debugger.paused", {"reason": "breakpoint"}),
        ]
    )
    client = make_client(transport)
    assert client.wait_event("Debugger.paused")["params"] == {"reason": "breakpoint"}


def test_wait_event_timeout():
    client = make_client(FakeTransport(), timeout=0.05)
    with pytest.raises(CDPError, match="超时"):
        run_bounded(lambda: client.wait_event("Debugger.paused"))


def test_wait_event_after_close():
    client = make_client(FakeTransport())
    client.close()
    with pytest.raises(CDPError, match="连接已关闭"):
        client.wait_event("Debugger.paused")


# --- 并发 ----------------------------------------------------------------------


def test_concurrent_sends_are_serialised():
    transport = EchoTransport()
    client = make_client(transport)
    errors: list[BaseException] = []
    received: list[int] = []
    barrier = threading.Barrier(2)

    def worker():
        try:
            barrier.wait(5)
            for _ in range(20):
                received.append(client.send("Runtime.evaluate")["echo"])
        except BaseException as exc:  # noqa: BLE001 - 汇总到主线程断言
            errors.append(exc)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
        assert not thread.is_alive(), "并发工作线程未在硬上限内结束"
    assert errors == []
    assert sorted(received) == list(range(1, 41))  # id 不串、不重
    ids = [json.loads(raw)["id"] for raw in transport.sent]
    assert ids == list(range(1, 41))  # 落盘顺序与 id 顺序一致（锁内取号）


# --- 写 / 收预算与串行化（M11） --------------------------------------------------


def test_write_is_bounded_by_deadline():
    transport = GatedSendTransport()
    client = make_client(transport, timeout=0.05)
    try:
        with pytest.raises(CDPError, match="超时"):
            run_bounded(lambda: client.send("Runtime.enable"))
        assert transport.write_entered.is_set()
        assert transport.sent == []  # 写被 deadline 打断，没有落盘
    finally:
        transport.release_send.set()
        transport.push(json.dumps({"id": 1, "result": {}}))


def test_recv_uses_remaining_budget_after_slow_write():
    """写消耗 0.3s 后，收的预算必须是 0.5s deadline 的剩余 0.2s（假时钟，无睡眠竞争）。"""
    clock = _FakeClock()
    transport = _ConsumingSendTransport(clock, consumed=0.3)
    client = make_client(transport, timeout=0.5, clock=clock)
    with pytest.raises(CDPError, match="超时"):
        client.send("Runtime.enable")
    assert len(transport.timeouts) == 2
    first, last = transport.timeouts
    # 精确到浮点噪声：写前是完整预算，收前只扣掉写入耗时（不是重置成名义值）。
    assert first == pytest.approx(0.5, abs=BUDGET_EPS)
    assert last == pytest.approx(0.2, abs=BUDGET_EPS)


def test_sends_are_serialised_under_overlap_probe():
    probe = SerializationProbe(hold=0.2)
    client = make_client(probe)
    errors: list[BaseException] = []
    results: list[dict] = []
    barrier = threading.Barrier(2)

    def worker():
        try:
            barrier.wait(5)
            results.append(client.send("Runtime.evaluate"))
        except BaseException as exc:  # noqa: BLE001 - 汇总到主线程断言
            errors.append(exc)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
        assert not thread.is_alive(), "并发工作线程未在硬上限内结束"
    assert errors == []
    assert probe.overlaps == []  # 任一请求在另一个请求的 recv 窗口内写入都会被记录
    assert sorted(result["echo"] for result in results) == [1, 2]


# --- 真实 Node inspector 冒烟 ---------------------------------------------------


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _smoke_missing_dependency() -> str | None:
    """真实冒烟的依赖门槛：node 与可选依赖 websocket-client 缺一即 skip。"""
    if shutil.which("node") is None:
        return MISSING_NODE
    if importlib.util.find_spec("websocket") is None:
        return MISSING_WEBSOCKET
    return None


_SMOKE_MISSING = _smoke_missing_dependency()


def test_node_smoke_requires_node(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert "node" in (_smoke_missing_dependency() or "")


def test_node_smoke_requires_websocket_dependency(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "node")
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    assert "websocket-client" in (_smoke_missing_dependency() or "")


def _wait_ws_url(port: int, process: subprocess.Popen, *, timeout: float = 15.0) -> str:
    deadline = time.monotonic() + timeout
    last_error: BaseException | None = None
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(f"node 提前退出（returncode={process.returncode}）")
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=0.5) as reply:
                targets = json.load(reply)
            for target in targets:
                url = target.get("webSocketDebuggerUrl")
                if url:
                    return url
        except (OSError, ValueError) as exc:
            last_error = exc
        time.sleep(0.1)
    raise AssertionError(f"等不到 inspector 端点：{last_error}")


@pytest.mark.skipif(_SMOKE_MISSING is not None, reason=_SMOKE_MISSING or "")
def test_real_node_inspector_smoke(tmp_path):
    port = _free_port()
    script = tmp_path / "keepalive.js"
    script.write_text("setInterval(() => {}, 1000);", encoding="utf-8")
    process = subprocess.Popen(
        [shutil.which("node"), f"--inspect-brk=127.0.0.1:{port}", str(script)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        ws_url = _wait_ws_url(port, process)
        client = CDPClient(ws_url, timeout=10.0)  # 缺省工厂：真实 websocket-client
        try:
            result = client.send("Runtime.evaluate", {"expression": "1 + 1", "returnByValue": True})
            assert result["result"]["value"] == 2
            with pytest.raises(CDPError, match="失败"):
                client.send("Runtime.noSuchMethod")
        finally:
            client.close()
            client.close()  # 幂等
    finally:
        process.terminate()
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(5)
