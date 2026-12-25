"""LLM 接入：transport 重试 / 错误分类 / 结构化适配 / 配置前缀。"""

from __future__ import annotations

import http.server
import json
import threading
from typing import ClassVar

import pytest

from loop_graph_core import llm as llm_mod
from loop_graph_core.llm import (
    AnthropicLLM,
    DisabledChatLLM,
    DisabledLLM,
    LLMConfig,
    LLMConfigError,
    LLMPermanentError,
    LLMResponseError,
    LLMTransientError,
    MockChatLLM,
    OpenAICompatLLM,
    ProviderNotImplementedError,
    StructuredChatAdapter,
    build_llm,
    chat_from_env,
    complete_structured,
    load_config,
    parse_json_object,
)


class StubHandler(http.server.BaseHTTPRequestHandler):
    """按脚本回放 HTTP 响应，并记录收到的请求。"""

    responses: ClassVar[list[tuple[int, str, dict[str, str]]]] = []
    requests: ClassVar[list[dict]] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        StubHandler.requests.append(
            {
                "path": self.path,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "body": json.loads(body),
            }
        )
        status, payload, headers = StubHandler.responses.pop(0)
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload.encode("utf-8"))

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def stub_server():
    StubHandler.responses = []
    StubHandler.requests = []
    server = http.server.HTTPServer(("127.0.0.1", 0), StubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join()


@pytest.fixture(autouse=True)
def no_real_sleep(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(llm_mod, "_sleep", sleeps.append)
    return sleeps


def _openai_payload(text: str) -> str:
    return json.dumps({"choices": [{"message": {"content": text}}]})


def test_openai_success(stub_server):
    StubHandler.responses = [(200, _openai_payload("hello"), {})]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k-123", model="m1")
    assert chat.complete("sys", "usr") == "hello"
    request = StubHandler.requests[0]
    assert request["path"] == "/chat/completions"
    assert request["headers"]["authorization"] == "Bearer k-123"
    assert request["body"]["messages"][0] == {"role": "system", "content": "sys"}


def test_transient_errors_are_retried(stub_server, monkeypatch):
    monkeypatch.setenv("LOOP_LLM_MAX_RETRIES", "2")
    StubHandler.responses = [
        (500, "boom", {}),
        (503, "unavailable", {}),
        (200, _openai_payload("ok"), {}),
    ]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    assert chat.complete("s", "u") == "ok"
    assert len(StubHandler.requests) == 3


def test_permanent_error_is_not_retried(stub_server):
    StubHandler.responses = [(401, "unauthorized", {})]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    with pytest.raises(LLMPermanentError) as info:
        chat.complete("s", "u")
    assert info.value.status == 401
    assert info.value.attempts == 1
    assert len(StubHandler.requests) == 1


def test_transient_exhausted(stub_server, monkeypatch):
    monkeypatch.setenv("LOOP_LLM_MAX_RETRIES", "1")
    StubHandler.responses = [(503, "down", {}), (503, "down", {})]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    with pytest.raises(LLMTransientError) as info:
        chat.complete("s", "u")
    assert info.value.attempts == 2


def test_retry_after_header_is_honoured(stub_server, monkeypatch, no_real_sleep):
    monkeypatch.setenv("LOOP_LLM_MAX_RETRIES", "1")
    StubHandler.responses = [(429, "slow down", {"Retry-After": "3"}), (200, _openai_payload("ok"), {})]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    assert chat.complete("s", "u") == "ok"
    assert no_real_sleep == [3.0]


def test_malformed_response(stub_server):
    StubHandler.responses = [(200, json.dumps({"nope": 1}), {})]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    with pytest.raises(LLMResponseError):
        chat.complete("s", "u")


def test_anthropic_transport(stub_server):
    StubHandler.responses = [
        (200, json.dumps({"content": [{"text": "a"}, {"text": "b"}]}), {})
    ]
    chat = AnthropicLLM(api_key="ak", model="claude", base_url=stub_server)
    assert chat.complete("sys", "usr") == "ab"
    request = StubHandler.requests[0]
    assert request["path"] == "/v1/messages"
    assert request["headers"]["x-api-key"] == "ak"


def test_openai_streaming(stub_server):
    sse = (
        'data: {"choices":[{"delta":{"content":"he"}}]}\n\n'
        'data: {"choices":[{"delta":{"content":"llo"}}]}\n\n'
        "data: [DONE]\n\n"
    )
    StubHandler.responses = [(200, sse, {"Content-Type": "text/event-stream"})]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    assert list(chat.stream("s", "u")) == ["he", "llo"]
    assert StubHandler.requests[0]["body"]["stream"] is True


def test_anthropic_streaming(stub_server):
    sse = (
        'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"text":"a"}}\n\n'
        'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"text":"b"}}\n\n'
        'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )
    StubHandler.responses = [(200, sse, {"Content-Type": "text/event-stream"})]
    chat = AnthropicLLM(api_key="ak", model="claude", base_url=stub_server)
    assert list(chat.stream("s", "u")) == ["a", "b"]


def test_stream_falls_back_to_whole_response(stub_server):
    # 没有 SSE Content-Type：按普通响应整体产出一次（provider 忽略 stream 参数时仍可用）。
    StubHandler.responses = [(200, _openai_payload("whole"), {})]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    assert list(chat.stream("s", "u")) == ["whole"]


def test_stream_retries_before_first_chunk(stub_server, monkeypatch):
    monkeypatch.setenv("LOOP_LLM_MAX_RETRIES", "1")
    sse = 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
    StubHandler.responses = [
        (500, "boom", {}),
        (200, sse, {"Content-Type": "text/event-stream"}),
    ]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    assert list(chat.stream("s", "u")) == ["ok"]
    assert len(StubHandler.requests) == 2


def test_mock_chat_stream():
    chat = MockChatLLM({"review": "hi"})
    assert list(chat.stream("[review] do it", "u")) == ["hi"]


def test_done_stops_the_stream(stub_server):
    # [DONE] 之后放一个合法「毒丸」块：若实现忽略 [DONE]，结果里会出现 POISON。
    sse = (
        'data: {"choices":[{"delta":{"content":"a"}}]}\n\n'
        "data: [DONE]\n\n"
        'data: {"choices":[{"delta":{"content":"POISON"}}]}\n\n'
    )
    StubHandler.responses = [(200, sse, {"Content-Type": "text/event-stream"})]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    assert list(chat.stream("s", "u")) == ["a"]


def test_sse_multiline_data_comments_and_crlf(stub_server):
    # 多行 data 按 SSE 规范用 \n 拼接后才是完整 JSON；注释行是心跳，必须忽略。
    sse = (
        ": heartbeat\r\n\r\n"
        'data: {"choices":\r\n'
        'data: [{"delta":{"content":"x"}}]}\r\n\r\n'
        "data: [DONE]\r\n\r\n"
    )
    StubHandler.responses = [(200, sse, {"Content-Type": "text/event-stream"})]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    assert list(chat.stream("s", "u")) == ["x"]


def test_stream_retries_mid_stream_before_first_chunk(stub_server, monkeypatch):
    monkeypatch.setenv("LOOP_LLM_MAX_RETRIES", "2")
    StubHandler.responses = [
        (200, "", {"Content-Type": "text/event-stream"}),
        (200, "", {"Content-Type": "text/event-stream"}),
    ]
    calls = []

    def flaky(response, *, decode_chunk, decode_whole):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionResetError("reset before any chunk")
        yield "ok"

    monkeypatch.setattr(llm_mod, "_iter_stream", flaky)
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    assert list(chat.stream("s", "u")) == ["ok"]
    assert len(StubHandler.requests) == 2


def test_stream_does_not_retry_after_first_chunk(stub_server, monkeypatch):
    monkeypatch.setenv("LOOP_LLM_MAX_RETRIES", "2")
    StubHandler.responses = [(200, "", {"Content-Type": "text/event-stream"})] * 3

    def broken(response, *, decode_chunk, decode_whole):
        yield "first"
        raise ConnectionResetError("reset after a chunk")

    monkeypatch.setattr(llm_mod, "_iter_stream", broken)
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    with pytest.raises(LLMTransientError):
        list(chat.stream("s", "u"))
    # 已产出内容后绝不重放请求（否则会重复输出）。
    assert len(StubHandler.requests) == 1


def test_complete_read_limit(stub_server, monkeypatch):
    monkeypatch.setattr(llm_mod, "MAX_RESPONSE_BYTES", 16)
    StubHandler.responses = [(200, _openai_payload("x" * 100), {})]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    with pytest.raises(LLMResponseError, match="limit"):
        chat.complete("s", "u")


def test_stream_read_limit(stub_server, monkeypatch):
    monkeypatch.setattr(llm_mod, "MAX_RESPONSE_BYTES", 16)
    sse = 'data: {"choices":[{"delta":{"content":"' + "x" * 100 + '"}}]}\n\n'
    StubHandler.responses = [(200, sse, {"Content-Type": "text/event-stream"})]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    with pytest.raises(LLMResponseError, match="limit"):
        list(chat.stream("s", "u"))


def test_complete_retries_read_stage(monkeypatch):
    """响应体读取阶段的连接中断也要重试（回归：重构曾把它移出重试循环）。"""
    monkeypatch.setenv("LOOP_LLM_MAX_RETRIES", "1")
    payload = _openai_payload("ok").encode()
    opens = {"count": 0}
    failed = {"once": False}

    class FlakyResponse:
        headers: ClassVar[dict] = {}

        def read(self, n=-1):
            if not failed["once"]:
                failed["once"] = True
                raise ConnectionResetError("reset while reading the body")
            return payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        opens["count"] += 1
        return FlakyResponse()

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    chat = OpenAICompatLLM(base_url="http://stub", api_key="k", model="m")
    assert chat.complete("s", "u") == "ok"
    assert opens["count"] == 2


def test_upstream_error_text_is_redacted(stub_server, monkeypatch):
    monkeypatch.setenv("LOOP_LLM_MAX_RETRIES", "0")
    StubHandler.responses = [(500, "api_key: sk-secret-123 boom", {})]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    with pytest.raises(LLMTransientError) as info:
        chat.complete("s", "u")
    assert "sk-secret-123" not in str(info.value)
    assert "***" in str(info.value)


def test_sse_empty_data_and_event_only_events(stub_server):
    # 空 data 事件与只有 event 的事件都不产出；后续合法事件不受影响。
    sse = (
        "data:\n\n"
        "event: ping\n\n"
        "\n\n"
        'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
        "data: [DONE]\n\n"
    )
    StubHandler.responses = [(200, sse, {"Content-Type": "text/event-stream"})]
    chat = OpenAICompatLLM(base_url=stub_server, api_key="k", model="m")
    assert list(chat.stream("s", "u")) == ["ok"]


class _FakeStreamResponse:
    """最小 HTTP 响应替身：迭代按脚本产出字节行（可在中途抛连接错误）。"""

    headers: ClassVar[dict] = {"Content-Type": "text/event-stream"}

    def __init__(self, lines: list[bytes], error: BaseException | None = None) -> None:
        self._lines = lines
        self._error = error

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def __iter__(self):
        yield from self._lines
        if self._error is not None:
            raise self._error


def test_real_iteration_retries_before_first_chunk(monkeypatch):
    """不替换 _iter_stream：真实迭代过程中、首块前的断流也要重试。"""
    monkeypatch.setenv("LOOP_LLM_MAX_RETRIES", "1")
    opens = {"count": 0}
    good = [
        b'data: {"choices":[{"delta":{"content":"ok"}}]}\n',
        b"\n",
        b"data: [DONE]\n",
        b"\n",
    ]

    def fake_urlopen(request, timeout=None):
        opens["count"] += 1
        if opens["count"] == 1:
            return _FakeStreamResponse([], ConnectionResetError("dropped before any chunk"))
        return _FakeStreamResponse(good)

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    chat = OpenAICompatLLM(base_url="http://stub", api_key="k", model="m")
    assert list(chat.stream("s", "u")) == ["ok"]
    assert opens["count"] == 2


def test_real_iteration_does_not_retry_after_first_chunk(monkeypatch):
    """不替换 _iter_stream：首块之后的断流绝不重放请求。"""
    monkeypatch.setenv("LOOP_LLM_MAX_RETRIES", "2")
    opens = {"count": 0}
    first = [b'data: {"choices":[{"delta":{"content":"first"}}]}\n', b"\n"]

    def fake_urlopen(request, timeout=None):
        opens["count"] += 1
        return _FakeStreamResponse(first, ConnectionResetError("dropped after a chunk"))

    monkeypatch.setattr(llm_mod.urllib.request, "urlopen", fake_urlopen)
    chat = OpenAICompatLLM(base_url="http://stub", api_key="k", model="m")
    with pytest.raises(LLMTransientError):
        list(chat.stream("s", "u"))
    assert opens["count"] == 1


def test_parse_json_object():
    assert parse_json_object('{"a": 1}') == {"a": 1}
    assert parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}
    assert parse_json_object('prefix {"a": 1} suffix') == {"a": 1}
    with pytest.raises(LLMResponseError):
        parse_json_object("not json")
    with pytest.raises(LLMResponseError):
        parse_json_object("[1, 2]")


def test_structured_chat_adapter():
    chat = MockChatLLM({"review": {"verdict": "go"}})
    adapter = StructuredChatAdapter(chat)
    assert adapter.complete("review", {"patch": "x"}) == {"verdict": "go"}
    # 未命中夹具时 mock 返回纯文本：适配器必须报畸形输出，而不是静默 {}。
    with pytest.raises(LLMResponseError):
        adapter.complete("unknown", {})


def test_load_config_prefix():
    env = {
        "LOOP_LLM_PROVIDER": "openai-compatible",
        "LOOP_LLM_API_KEY": "k",
        "LOOP_LLM_MODEL": "m",
    }
    config = load_config(env)
    assert (config.provider, config.api_key, config.model) == ("openai-compatible", "k", "m")

    legacy = {"GDW_LLM_PROVIDER": "anthropic", "GDW_LLM_API_KEY": "ak"}
    assert load_config(legacy, prefix="GDW_LLM").provider == "anthropic"
    with pytest.raises(LLMConfigError):
        load_config({"LOOP_LLM_PROVIDER": "openai-compatible"})  # 缺 key
    with pytest.raises(LLMConfigError):
        load_config({"LOOP_LLM_PROVIDER": "nope"})


def test_load_config_provider_none():
    config = load_config({"LOOP_LLM_PROVIDER": "none"})
    assert config.provider == "none"
    assert config.api_key is None

    # 别名 disabled 归一为 none；不要求 API key。
    assert load_config({"LOOP_LLM_PROVIDER": "disabled"}).provider == "none"
    legacy = load_config({"GDW_LLM_PROVIDER": "disabled"}, prefix="GDW_LLM")
    assert legacy.provider == "none"


def test_chat_from_env_provider_none():
    for value in ("none", "disabled"):
        chat = chat_from_env({"LOOP_LLM_PROVIDER": value})
        assert isinstance(chat, DisabledChatLLM)
        with pytest.raises(ProviderNotImplementedError, match="未启用 LLM"):
            chat.complete("s", "u")
        with pytest.raises(ProviderNotImplementedError, match="未启用 LLM"):
            chat.stream("s", "u")


def test_build_llm_provider_none():
    llm = build_llm(LLMConfig(provider="none"))
    assert isinstance(llm, DisabledLLM)
    with pytest.raises(ProviderNotImplementedError, match="未启用 LLM"):
        llm.complete("node", {"x": 1})


def test_load_config_defaults_to_mock():
    config = load_config({})
    assert config.provider == "mock"
    assert config.api_key is None
    assert config.base_url is None


@pytest.mark.parametrize(
    "raw",
    ["none", "NONE", " None ", "disabled", "DISABLED", " Disabled "],
)
def test_provider_none_normalized_across_entries(raw):
    config = load_config({"LOOP_LLM_PROVIDER": raw})
    assert config.provider == "none"
    assert config.api_key is None
    assert isinstance(chat_from_env({"LOOP_LLM_PROVIDER": raw}), DisabledChatLLM)
    assert isinstance(build_llm(LLMConfig(provider=raw)), DisabledLLM)


@pytest.mark.parametrize("provider", ["none", "disabled"])
def test_build_llm_none_beats_injected_chat(provider):
    calls: list[str] = []

    class RecordingChat:
        def complete(self, system: str, user: str, *, json_mode: bool = False) -> str:
            calls.append(system)
            return '{"ok": true}'

    llm = build_llm(LLMConfig(provider=provider), chat=RecordingChat())
    assert isinstance(llm, DisabledLLM)
    with pytest.raises(ProviderNotImplementedError, match="未启用 LLM"):
        llm.complete("node", {})
    assert calls == []


def test_build_llm_rejects_unknown_provider():
    with pytest.raises(LLMConfigError):
        build_llm(LLMConfig(provider="nope"), chat=MockChatLLM())


def test_disabled_error_does_not_leak_key():
    secret = "sk-NONE-SECRET-987"
    config = load_config({"LOOP_LLM_PROVIDER": "none", "LOOP_LLM_API_KEY": secret})
    assert secret not in repr(config)
    with pytest.raises(ProviderNotImplementedError) as info:
        build_llm(config).complete("node", {})
    assert secret not in str(info.value)
    chat = chat_from_env({"LOOP_LLM_PROVIDER": "none", "LOOP_LLM_API_KEY": secret})
    assert isinstance(chat, DisabledChatLLM)
    with pytest.raises(ProviderNotImplementedError) as info:
        chat.complete("system", "user")
    assert secret not in str(info.value)


def test_chat_from_env_defaults():
    assert isinstance(chat_from_env({}), MockChatLLM)
    chat = chat_from_env({"LOOP_LLM_API_KEY": "k"})
    assert isinstance(chat, OpenAICompatLLM)
    with pytest.raises(LLMConfigError):
        chat_from_env({"LOOP_LLM_PROVIDER": "nope"})
    with pytest.raises(LLMConfigError):
        load_config({"LOOP_LLM_PROVIDER": "nope"})


def test_complete_structured_retries_with_validation_error():
    seen_requests = []

    def validate(data):
        if data.get("value") != "ok":
            from loop_graph_core.llm import NodeOutputError

            raise NodeOutputError("value 必须是 ok")
        return data

    class RecordingLLM:
        def complete(self, node_name, request, *, case_id=None):
            seen_requests.append(dict(request))
            if len(seen_requests) == 1:
                return {"value": "bad"}
            return {"value": "ok"}

    assert complete_structured(RecordingLLM(), "node", {"x": 1}, validate) == {"value": "ok"}
    assert seen_requests[1]["validation_error"] == "value 必须是 ok"


def test_transport_api_key_is_not_exported():
    """M3（G14/S02）：key 只在私有槽位：repr / str / vars / pickle 都不带出；只读 property 可用。"""
    import pickle

    from loop_graph_core.llm import AnthropicLLM, OpenAICompatLLM

    for llm in (
        OpenAICompatLLM(base_url="http://x", api_key="sk-SECRET-123", model="m"),
        AnthropicLLM(api_key="sk-SECRET-123", model="m"),
    ):
        assert llm.api_key == "sk-SECRET-123"
        with pytest.raises(AttributeError):
            llm.api_key = "other"  # 只读 property
        assert "sk-SECRET-123" not in repr(llm)
        assert "sk-SECRET-123" not in str(llm)
        with pytest.raises(TypeError):
            vars(llm)  # __slots__：没有 __dict__，通用对象导出拿不到凭据
        restored = pickle.loads(pickle.dumps(llm))
        assert restored.api_key == ""  # 凭据不随 pickle 传播
        assert "sk-SECRET-123" not in repr(restored)
