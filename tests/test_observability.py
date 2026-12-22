"""可观测性钩子：协议 / no-op 默认 / 注入 recorder / 关键路径埋点 / 零硬依赖。"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import datetime, timezone
from types import TracebackType
from typing import Any

import pytest

from loop_graph_core import llm as llm_mod
from loop_graph_core.clock import FixedClock
from loop_graph_core.graph import END, GraphSpec, compile_graph
from loop_graph_core.llm import LLMPermanentError, OpenAICompatLLM, post_json_with_retry
from loop_graph_core.observability import (
    NoopObservability,
    get_observability,
    safe_count,
    safe_log,
    safe_observe,
    set_observability,
    span,
)
from loop_graph_core.provider_login import list_integrations
from loop_graph_core.session import resume_thread, run_thread
from loop_graph_core.store import (
    LockTimeoutError,
    StateTooLargeError,
    save_state,
    thread_lock,
)
from loop_graph_core.tool_loop import (
    Tool,
    ToolChoice,
    ToolLoopConfig,
    ToolRegistry,
    tool_loop_node,
)

CLOCK = FixedClock(datetime(2026, 12, 22, 3, 0, 0, tzinfo=timezone.utc))
ALLOWED = {"thread_id", "entry_mode", "status", "phase", "events", "n"}


# --- 测试用 recorder -----------------------------------------------------------


class RecordingSpan:
    """记录属性与错误的 span 句柄。"""

    def __init__(self, name: str, attributes: dict[str, Any]) -> None:
        self.name = name
        self.attributes = dict(attributes)
        self.errors: list[BaseException] = []

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def record_error(self, exc: BaseException) -> None:
        self.errors.append(exc)


class _RecordingSpanContext:
    def __init__(self, handle: RecordingSpan) -> None:
        self._handle = handle

    def __enter__(self) -> RecordingSpan:
        return self._handle

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        return False


class Recorder:
    """实现 Observability 协议的测试记录器。"""

    def __init__(self) -> None:
        self.logs: list[tuple[str, str, dict[str, Any]]] = []
        self.counts: list[tuple[str, int, dict[str, Any]]] = []
        self.observations: list[tuple[str, float, dict[str, Any]]] = []
        self.spans: list[RecordingSpan] = []

    def log(self, level: str, message: str, **fields: Any) -> None:
        self.logs.append((level, message, fields))

    def count(self, name: str, value: int = 1, **tags: Any) -> None:
        self.counts.append((name, value, tags))

    def observe(self, name: str, value: float, **tags: Any) -> None:
        self.observations.append((name, value, tags))

    def span(self, name: str, **attributes: Any) -> _RecordingSpanContext:
        handle = RecordingSpan(name, attributes)
        self.spans.append(handle)
        return _RecordingSpanContext(handle)

    def span_names(self) -> list[str]:
        return [item.name for item in self.spans]

    def count_names(self) -> list[str]:
        return [item[0] for item in self.counts]

    def observation_names(self) -> list[str]:
        return [item[0] for item in self.observations]


class Broken:
    """所有钩子都抛异常的观测器：业务行为必须保持不变。"""

    def log(self, level: str, message: str, **fields: Any) -> None:
        raise RuntimeError("log hook failed")

    def count(self, name: str, value: int = 1, **tags: Any) -> None:
        raise RuntimeError("count hook failed")

    def observe(self, name: str, value: float, **tags: Any) -> None:
        raise RuntimeError("observe hook failed")

    def span(self, name: str, **attributes: Any) -> Any:
        raise RuntimeError("span hook failed")


class _BrokenHandle:
    def set_attribute(self, key: str, value: Any) -> None:
        raise RuntimeError("attribute hook failed")

    def record_error(self, exc: BaseException) -> None:
        raise RuntimeError("record hook failed")


class _BrokenSpanContext:
    def __enter__(self) -> _BrokenHandle:
        return _BrokenHandle()

    def __exit__(self, *_exc: object) -> None:
        raise RuntimeError("exit hook failed")


class BrokenHandles(Broken):
    """span 能打开，但句柄方法与 exit 也失败。"""

    def span(self, name: str, **attributes: Any) -> Any:
        return _BrokenSpanContext()


@pytest.fixture(autouse=True)
def _restore_observability() -> Iterator[None]:
    """每个测试结束后恢复注入点：断言失败也不泄漏全局状态。"""
    previous = get_observability()
    yield
    set_observability(previous)


@pytest.fixture
def recorder() -> Iterator[Recorder]:
    """注入 recorder，测试结束后恢复原来的实现。"""
    rec = Recorder()
    previous = set_observability(rec)
    try:
        yield rec
    finally:
        set_observability(previous)


@pytest.fixture
def broken() -> Iterator[Broken]:
    observer = Broken()
    previous = set_observability(observer)
    try:
        yield observer
    finally:
        set_observability(previous)


@pytest.fixture
def broken_handles() -> Iterator[BrokenHandles]:
    observer = BrokenHandles()
    previous = set_observability(observer)
    try:
        yield observer
    finally:
        set_observability(previous)


# --- 协议与默认实现 -------------------------------------------------------------


def test_default_is_noop() -> None:
    previous = set_observability(None)
    try:
        observability = get_observability()
        assert isinstance(observability, NoopObservability)
        observability.log("info", "hello", node="n")
        observability.count("counter", 2, tag="t")
        observability.observe("histogram", 1.5, tag="t")
        with observability.span("op", engine="minigraph") as handle:
            handle.set_attribute("key", 1)
            handle.record_error(RuntimeError("ignored"))
    finally:
        set_observability(previous)


def test_set_observability_returns_previous_and_restores() -> None:
    before = get_observability()
    rec = Recorder()
    assert set_observability(rec) is before
    assert get_observability() is rec
    assert set_observability(None) is rec
    assert isinstance(get_observability(), NoopObservability)
    set_observability(before)


def test_recorder_receives_log_count_observe(recorder: Recorder) -> None:
    observability = get_observability()
    observability.log("warning", "slow node", node="work")
    observability.count("node.calls", 3, node="work")
    observability.observe("node.duration_ms", 12.5, node="work")
    assert recorder.logs == [("warning", "slow node", {"node": "work"})]
    assert recorder.counts == [("node.calls", 3, {"node": "work"})]
    assert recorder.observations == [("node.duration_ms", 12.5, {"node": "work"})]


def test_span_records_attributes_and_duration(recorder: Recorder) -> None:
    with span("outer", engine="minigraph") as handle:
        handle.set_attribute("step", 1)
    [recorded] = recorder.spans
    assert recorded.name == "outer"
    assert recorded.attributes["engine"] == "minigraph"
    assert recorded.attributes["step"] == 1
    assert recorded.attributes["duration_ms"] >= 0
    assert recorded.errors == []


def test_span_records_error_and_reraises(recorder: Recorder) -> None:
    failure = ValueError("boom")
    with pytest.raises(ValueError) as info, span("failing", phase="work"):
        raise failure
    assert info.value is failure  # 业务侧拿到原始异常
    [recorded] = recorder.spans
    # 适配器只拿安全视图（类型 + 摘要），不是原始异常对象（M4）。
    assert len(recorded.errors) == 1
    assert recorded.errors[0] is not failure
    assert str(recorded.errors[0]) == "ValueError: boom"
    assert "duration_ms" in recorded.attributes


def test_span_survives_broken_hooks(broken: Broken) -> None:
    """钩子自身失败不得改变被观测流程（不改行为）。"""
    with span("op", engine="minigraph") as handle:
        handle.set_attribute("k", 1)
        handle.record_error(RuntimeError("ignored"))


def test_span_handle_failures_are_swallowed(broken_handles: BrokenHandles) -> None:
    with span("op") as handle:
        handle.set_attribute("k", 1)
        handle.record_error(RuntimeError("ignored"))


class _ExitRecorder:
    """span 可打开，并记录传给 __exit__ 的异常三元组。"""

    def __init__(self) -> None:
        self.exits: list[tuple[Any, Any, Any]] = []

    def span(self, name: str, **attributes: Any) -> Any:
        exits = self.exits

        class Context:
            def __enter__(self) -> RecordingSpan:
                return RecordingSpan(name, attributes)

            def __exit__(
                self,
                exc_type: type[BaseException] | None,
                exc: BaseException | None,
                tb: TracebackType | None,
            ) -> None:
                exits.append((exc_type, exc, tb))

        return Context()


def test_span_reports_exception_to_exit() -> None:
    observer = _ExitRecorder()
    set_observability(observer)
    failure = ValueError("boom")
    with pytest.raises(ValueError), span("op"):
        raise failure
    [(exc_type, exc, tb)] = observer.exits
    assert exc_type is ValueError
    assert exc is failure
    assert tb is not None


def test_safe_helpers_swallow_hook_failures(broken: Broken) -> None:
    safe_log("info", "message", node="n")
    safe_count("counter", 2, tag="t")
    safe_observe("histogram", 1.5, tag="t")


# --- 关键路径埋点 ---------------------------------------------------------------


def _entry(state: dict[str, Any]) -> dict[str, Any]:
    if state.get("entry_mode") in ("approve", "reject"):
        return {"status": "awaiting_approval"}
    return {"status": "running"}


def _work(state: dict[str, Any]) -> dict[str, Any]:
    return {"n": state.get("n", 0) + 1, "status": "awaiting_approval"}


def _done(state: dict[str, Any]) -> dict[str, Any]:
    return {"status": "done"}


def _route(state: dict[str, Any]) -> str:
    return "done" if state.get("entry_mode") in ("approve", "reject") else "work"


def _spec() -> GraphSpec:
    return GraphSpec(
        entry="entry",
        nodes={"entry": _entry, "work": _work, "done": _done},
        edges={"work": END, "done": END},
        conditional_edges={"entry": _route},
    )


def test_graph_invoke_emits_span(recorder: Recorder) -> None:
    compiled = compile_graph(_spec(), max_steps=16)
    compiled.invoke({"thread_id": "t1", "entry_mode": "run"})
    [recorded] = [item for item in recorder.spans if item.name == "graph.invoke"]
    assert recorded.attributes["engine"] == compiled.engine
    assert recorded.attributes["node_count"] == 3
    assert recorded.attributes["duration_ms"] >= 0


def test_graph_invoke_span_records_error(recorder: Recorder) -> None:
    def explode(state: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("node failed")

    spec = GraphSpec(entry="explode", nodes={"explode": explode}, edges={"explode": END})
    compiled = compile_graph(spec, max_steps=8)
    with pytest.raises(RuntimeError, match="node failed"):
        compiled.invoke({})
    [recorded] = [item for item in recorder.spans if item.name == "graph.invoke"]
    assert [type(item) for item in recorded.errors] == [RuntimeError]


def test_session_run_and_resume_emit(recorder: Recorder, tmp_path: Any) -> None:
    kwargs: dict[str, Any] = {
        "home": tmp_path,
        "clock": CLOCK,
        "max_steps": 16,
        "allowed_keys": ALLOWED,
    }
    final = run_thread(
        _spec(), {"thread_id": "t1", "entry_mode": "run"}, thread_id="t1", **kwargs
    )
    assert final["status"] == "awaiting_approval"
    assert "session.run_thread" in recorder.span_names()
    assert "graph.invoke" in recorder.span_names()
    assert ("store.thread_lock", 1, {"outcome": "acquired"}) in recorder.counts

    resumed = resume_thread(_spec(), "t1", decision="approve", **kwargs)
    assert resumed["status"] == "done"
    assert ("session.resume", 1, {"decision": "approve"}) in recorder.counts
    assert "session.resume_thread" in recorder.span_names()


def test_save_state_emits_count_and_observations(recorder: Recorder, tmp_path: Any) -> None:
    save_state(tmp_path / "thread", {"status": "done"})
    assert ("store.save_state", 1, {"outcome": "ok"}) in recorder.counts
    assert "store.save_state.bytes" in recorder.observation_names()
    assert "store.save_state.duration_ms" in recorder.observation_names()


class _ScriptedLLM:
    """先调一次指定工具，再收敛。"""

    def __init__(self, tool: str = "echo") -> None:
        self.tool = tool
        self.calls = 0

    def choose_tool(self, *, messages: Any, tools: Any) -> ToolChoice:
        self.calls += 1
        if self.calls == 1:
            return ToolChoice(tool=self.tool, arguments={"text": "hi"})
        return ToolChoice(content="done")


def test_tool_loop_step_emits(recorder: Recorder) -> None:
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="echo",
            description="",
            parameters={},
            executor=lambda arguments: arguments["text"],
        )
    )
    node = tool_loop_node(registry, _ScriptedLLM(), config=ToolLoopConfig(max_steps=4))
    result = node({})
    assert result["final_answer"] == "done"
    assert recorder.count_names().count("tool_loop.step") == 2
    steps = [item for item in recorder.spans if item.name == "tool_loop.step"]
    assert [item.attributes["step"] for item in steps] == [1, 2]
    assert steps[1].attributes["converged"] is True


def test_tool_loop_continues_when_hooks_break(broken_handles: BrokenHandles) -> None:
    """工具异常必须仍记为观察值继续，不得被 record_error 钩子中断。"""

    def explode(arguments: Any) -> Any:
        raise RuntimeError("tool boom")

    registry = ToolRegistry()
    registry.register(Tool(name="explode", description="", parameters={}, executor=explode))
    node = tool_loop_node(
        registry, _ScriptedLLM(tool="explode"), config=ToolLoopConfig(max_steps=4)
    )
    result = node({})
    assert result["final_answer"] == "done"
    [record] = result["tool_history"]
    assert record["error"] == "RuntimeError（异常原文已省略）"


def test_save_state_keeps_domain_error_when_hooks_break(broken: Broken, tmp_path: Any) -> None:
    with pytest.raises(StateTooLargeError):
        save_state(tmp_path / "thread", {"payload": "x" * 64}, max_bytes=8)
    # 成功路径也不得因钩子失败而报错。
    save_state(tmp_path / "thread", {"ok": True})


def test_thread_lock_timeout_survives_broken_hooks(broken: Broken, tmp_path: Any) -> None:
    directory = tmp_path / "thread"
    holding = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with thread_lock(directory):
            holding.set()
            release.wait(5)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    try:
        assert holding.wait(5)
        with pytest.raises(LockTimeoutError), thread_lock(directory, timeout_s=0.05):
            pass
    finally:
        release.set()
        thread.join(5)


def test_session_runs_when_hooks_break(broken: Broken, tmp_path: Any) -> None:
    kwargs: dict[str, Any] = {
        "home": tmp_path,
        "clock": CLOCK,
        "max_steps": 16,
        "allowed_keys": ALLOWED,
    }
    final = run_thread(
        _spec(), {"thread_id": "t1", "entry_mode": "run"}, thread_id="t1", **kwargs
    )
    assert final["status"] == "awaiting_approval"
    resumed = resume_thread(_spec(), "t1", decision="approve", **kwargs)
    assert resumed["status"] == "done"


class _FakeHTTPResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self, size: int = -1) -> bytes:
        return self._payload

    def __enter__(self) -> _FakeHTTPResponse:  # noqa: PYI034 - 保持 Python 3.10 兼容
        return self

    def __exit__(self, *_exc: object) -> None:
        pass


class _FakeStreamResponse:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = lines
        self.headers = {"Content-Type": "text/event-stream"}

    def __iter__(self) -> Iterator[bytes]:
        return iter(self._lines)

    def __enter__(self) -> _FakeStreamResponse:  # noqa: PYI034 - 保持 Python 3.10 兼容
        return self

    def __exit__(self, *_exc: object) -> None:
        pass


def _openai_payload(text: str) -> bytes:
    return json.dumps({"choices": [{"message": {"content": text}}]}).encode("utf-8")


def test_llm_complete_emits_span_and_observation(recorder: Recorder, monkeypatch: Any) -> None:
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda request, timeout=None: _FakeHTTPResponse(_openai_payload("hello")),
    )
    request = urllib.request.Request(
        "http://stub.invalid/chat/completions", data=b"{}", method="POST"
    )
    text = post_json_with_retry(
        request, 1.0, provider="openai-compatible", decoder=lambda raw: raw.decode("utf-8")
    )
    assert "hello" in text
    [recorded] = [item for item in recorder.spans if item.name == "llm.complete"]
    assert recorded.attributes["provider"] == "openai-compatible"
    assert "llm.complete.duration_ms" in recorder.observation_names()
    assert "llm.complete" in recorder.count_names()


def test_llm_retry_is_counted(recorder: Recorder, monkeypatch: Any) -> None:
    monkeypatch.setattr(llm_mod, "_sleep", lambda seconds: None)
    responses: list[Any] = [
        urllib.error.HTTPError(
            "http://stub.invalid", 503, "unavailable", {}, io.BytesIO(b"down")
        ),
        _FakeHTTPResponse(_openai_payload("ok")),
    ]

    def opener(request: Any, timeout: Any = None) -> Any:
        item = responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(urllib.request, "urlopen", opener)
    request = urllib.request.Request(
        "http://stub.invalid/chat/completions", data=b"{}", method="POST"
    )
    assert post_json_with_retry(
        request, 1.0, provider="stub", decoder=lambda raw: raw.decode("utf-8"), max_retries=1
    )
    assert ("llm.complete.retry", 1, {"provider": "stub"}) in recorder.counts


def test_llm_stream_emits_span(recorder: Recorder, monkeypatch: Any) -> None:
    lines = [
        b'data: {"choices": [{"delta": {"content": "hi"}}]}\n',
        b"\n",
        b"data: [DONE]\n",
        b"\n",
    ]
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda request, timeout=None: _FakeStreamResponse(lines)
    )
    chat = OpenAICompatLLM(base_url="http://stub.invalid", api_key="k", model="m")
    assert list(chat.stream("s", "u")) == ["hi"]
    assert "llm.stream" in recorder.span_names()
    assert "llm.stream.duration_ms" in recorder.observation_names()


def test_llm_complete_returns_when_hooks_break(broken: Broken, monkeypatch: Any) -> None:
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda request, timeout=None: _FakeHTTPResponse(_openai_payload("hello")),
    )
    request = urllib.request.Request(
        "http://stub.invalid/chat/completions", data=b"{}", method="POST"
    )
    raw = post_json_with_retry(
        request, 1.0, provider="stub", decoder=lambda data: data.decode("utf-8")
    )
    assert "hello" in raw


def test_llm_complete_keeps_original_error_when_hooks_break(
    broken: Broken, monkeypatch: Any
) -> None:
    def opener(request: Any, timeout: Any = None) -> Any:
        raise urllib.error.HTTPError(
            "http://stub.invalid", 401, "unauthorized", {}, io.BytesIO(b"no")
        )

    monkeypatch.setattr(urllib.request, "urlopen", opener)
    request = urllib.request.Request(
        "http://stub.invalid/chat/completions", data=b"{}", method="POST"
    )
    with pytest.raises(LLMPermanentError):
        post_json_with_retry(request, 1.0, provider="stub", decoder=lambda data: data.decode())


def test_llm_stream_completes_when_hooks_break(broken: Broken, monkeypatch: Any) -> None:
    lines = [
        b'data: {"choices": [{"delta": {"content": "hi"}}]}\n',
        b"\n",
        b"data: [DONE]\n",
        b"\n",
    ]
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda request, timeout=None: _FakeStreamResponse(lines)
    )
    chat = OpenAICompatLLM(base_url="http://stub.invalid", api_key="k", model="m")
    assert list(chat.stream("s", "u")) == ["hi"]


def test_provider_login_cli_emits_span(recorder: Recorder, tmp_path: Any) -> None:
    script = tmp_path / "fake_opencode.py"
    script.write_text(
        "print('Integration      Label        Source')\n"
        "print('OpenCode Go      opencode     stored')\n",
        encoding="utf-8",
    )
    env = dict(os.environ, OPENCODE_BIN=f'"{sys.executable}" "{script}"')
    integrations = list_integrations(env)
    assert [item.integration for item in integrations] == ["OpenCode Go"]
    [recorded] = [item for item in recorder.spans if item.name == "provider_login.auth_list"]
    assert recorded.attributes["timeout_s"] > 0
    assert recorded.errors == []


# --- 零硬依赖 -------------------------------------------------------------------


def test_zero_hard_dependency_on_opentelemetry() -> None:
    """在 opentelemetry 不可导入的进程里，observability 仍能完整工作。"""
    script = (
        "import sys\n"
        "sys.modules['opentelemetry'] = None\n"
        "from loop_graph_core import observability\n"
        "observability.get_observability().count('probe')\n"
        "with observability.span('probe'):\n"
        "    pass\n"
        "print('ok')\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
        env=dict(os.environ),
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "ok"


def test_span_hands_adapters_a_safe_error_view():
    """M4：record_error 只拿安全摘要（类型 + 脱敏短摘要），不含完整 prompt。"""
    from contextlib import nullcontext

    from loop_graph_core.observability import set_observability, span

    recorded: dict[str, str] = {}

    class RecordingSpan:
        def set_attribute(self, key, value):
            pass

        def record_error(self, exc):
            recorded["type"] = type(exc).__name__
            recorded["text"] = str(exc)
            recorded["repr"] = repr(exc)

    class RecordingObservability:
        def log(self, level, message, **fields):
            pass

        def count(self, name, value=1, **tags):
            pass

        def observe(self, name, value, **tags):
            pass

        def span(self, name, **attributes):
            return nullcontext(RecordingSpan())

    previous = set_observability(RecordingObservability())
    try:
        with pytest.raises(RuntimeError), span("probe"):
            raise RuntimeError(
                "token sk-0123456789abcdefghijklmn " + "长正文。" * 100 + " SENTINEL-PROMPT"
            )
    finally:
        set_observability(previous)

    assert "SENTINEL-PROMPT" not in recorded["text"]
    assert "SENTINEL-PROMPT" not in recorded["repr"]
    assert "sk-0123456789abcdefghijklmn" not in recorded["text"]
    assert recorded["type"] == "RuntimeError"  # 类型名作为元数据保留
