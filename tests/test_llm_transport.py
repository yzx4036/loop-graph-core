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
    LLMConfigError,
    LLMPermanentError,
    LLMResponseError,
    LLMTransientError,
    MockChatLLM,
    OpenAICompatLLM,
    StructuredChatAdapter,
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


def test_chat_from_env_defaults():
    assert isinstance(chat_from_env({}), MockChatLLM)
    chat = chat_from_env({"LOOP_LLM_API_KEY": "k"})
    assert isinstance(chat, OpenAICompatLLM)
    with pytest.raises(LLMConfigError):
        chat_from_env({"LOOP_LLM_PROVIDER": "nope"})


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
