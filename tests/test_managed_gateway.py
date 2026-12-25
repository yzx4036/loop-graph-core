"""托管网关最小原型安全边界测试（stdlib + 临时端口 + 假上游）。"""

from __future__ import annotations

import http.client
import http.server
import json
import threading
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from managed_gateway import server as gateway

CHAT_PATH = "/v1/chat/completions"


class _UpstreamHandler(http.server.BaseHTTPRequestHandler):
    """假上游：记录收到的请求，并按队列回放响应。"""

    def do_GET(self) -> None:
        self._record()

    def do_POST(self) -> None:
        self._record()

    def _record(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length > 0 else b""
        server: _UpstreamServer = self.server  # type: ignore[assignment]
        server.requests.append(
            {
                "method": self.command,
                "path": self.path,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "body": raw,
            }
        )
        if not server.responses:
            status, headers, body = 500, {"Content-Type": "application/json"}, b'{"error":"no queued response"}'
        else:
            status, headers, body = server.responses.pop(0)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        pass


class _UpstreamServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int]) -> None:
        super().__init__(address, _UpstreamHandler)
        self.requests: list[dict[str, Any]] = []
        self.responses: list[tuple[int, dict[str, str], bytes | str]] = []

    def queue(self, status: int, body: bytes | str = b"", headers: dict[str, str] | None = None) -> None:
        self.responses.append((status, dict(headers or {}), body))


@pytest.fixture
def upstream_factory() -> Iterator[Callable[[], _UpstreamServer]]:
    servers: list[_UpstreamServer] = []

    def make() -> _UpstreamServer:
        server = _UpstreamServer(("127.0.0.1", 0))
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def gateway_factory() -> Iterator[Callable[..., gateway.GatewayServer]]:
    servers: list[gateway.GatewayServer] = []

    def make(**overrides: Any) -> gateway.GatewayServer:
        product_token = overrides.pop("product_token", "product-token")
        config = gateway.GatewayConfig(port=0, product_token=product_token, **overrides)
        server = gateway.create_server(config)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.shutdown()
        server.server_close()


def _upstream_url(server: _UpstreamServer) -> str:
    return f"http://127.0.0.1:{server.server_port}/v1"


def _request(
    server: gateway.GatewayServer,
    method: str = "POST",
    path: str = CHAT_PATH,
    *,
    body: Any = None,
    token: str | None = "product-token",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    host, port = server.server_address[:2]
    connection = http.client.HTTPConnection(str(host), int(port), timeout=10)
    payload: bytes | None = None
    all_headers: dict[str, str] = {}
    if body is not None:
        if isinstance(body, bytes):
            payload = body
        elif isinstance(body, str):
            payload = body.encode("utf-8")
        else:
            payload = json.dumps(body).encode("utf-8")
        all_headers["Content-Type"] = "application/json"
    if token is not None:
        all_headers["Authorization"] = f"Bearer {token}"
    if headers:
        all_headers.update(headers)
    try:
        connection.request(method, path, body=payload, headers=all_headers)
        response = connection.getresponse()
        raw = response.read()
        return response.status, {key.lower(): value for key, value in response.getheaders()}, raw
    finally:
        connection.close()


def _json(raw: bytes) -> dict[str, Any]:
    return json.loads(raw.decode("utf-8"))


def _chat_body(**extra: Any) -> dict[str, Any]:
    return {"model": "client-model", "messages": [{"role": "user", "content": "hello"}], **extra}


def test_from_env_requires_token_in_upstream_mode():
    with pytest.raises(ValueError, match="PRODUCT_TOKEN"):
        gateway.GatewayConfig.from_env({"UPSTREAM_BASE_URL": "http://127.0.0.1:9/v1"})
    with pytest.raises(ValueError, match="PRODUCT_TOKEN"):
        gateway.GatewayConfig.from_env(
            {"UPSTREAM_BASE_URL": "http://127.0.0.1:9/v1", "PRODUCT_TOKEN": "   "}
        )

    mock_config = gateway.GatewayConfig.from_env({})
    assert mock_config.upstream_base_url is None
    assert mock_config.product_token == gateway.DEMO_PRODUCT_TOKEN

    upstream_config = gateway.GatewayConfig.from_env(
        {"UPSTREAM_BASE_URL": "http://127.0.0.1:9/v1", "PRODUCT_TOKEN": "tok"}
    )
    assert upstream_config.product_token == "tok"
    assert upstream_config.upstream_base_url == "http://127.0.0.1:9/v1"


def test_main_rejects_upstream_mode_without_product_token(monkeypatch, capsys):
    monkeypatch.delenv("PRODUCT_TOKEN", raising=False)
    monkeypatch.setenv("UPSTREAM_BASE_URL", "http://127.0.0.1:9/v1")
    assert gateway.main() != 0
    captured = capsys.readouterr()
    assert "PRODUCT_TOKEN" in captured.err


def test_demo_token_rejected_in_upstream_mode(monkeypatch, capsys):
    with pytest.raises(ValueError, match="PRODUCT_TOKEN"):
        gateway.GatewayConfig.from_env(
            {"UPSTREAM_BASE_URL": "http://127.0.0.1:9/v1", "PRODUCT_TOKEN": gateway.DEMO_PRODUCT_TOKEN}
        )
    with pytest.raises(ValueError, match="PRODUCT_TOKEN"):
        gateway.GatewayConfig(
            upstream_base_url="http://127.0.0.1:9/v1",
            product_token=gateway.DEMO_PRODUCT_TOKEN,
        )
    # 直接构造上游配置且不传 token：缺省 demo token 同样被拒绝。
    with pytest.raises(ValueError, match="PRODUCT_TOKEN"):
        gateway.GatewayConfig(upstream_base_url="http://127.0.0.1:9/v1")
    # 直接构造空白 token 同样拒绝（from_env 已拒绝，构造路径保持一致）。
    with pytest.raises(ValueError, match="PRODUCT_TOKEN"):
        gateway.GatewayConfig(upstream_base_url="http://127.0.0.1:9/v1", product_token="   ")

    mock_config = gateway.GatewayConfig.from_env({"PRODUCT_TOKEN": gateway.DEMO_PRODUCT_TOKEN})
    assert mock_config.upstream_base_url is None
    assert mock_config.uses_demo_token

    monkeypatch.setenv("UPSTREAM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("PRODUCT_TOKEN", gateway.DEMO_PRODUCT_TOKEN)
    assert gateway.main() != 0
    assert "PRODUCT_TOKEN" in capsys.readouterr().err


def test_mock_mode_allows_demo_token(gateway_factory):
    server = gateway_factory(product_token=gateway.DEMO_PRODUCT_TOKEN)
    status, _, raw = _request(server, body=_chat_body(), token=gateway.DEMO_PRODUCT_TOKEN)
    assert status == 200
    assert _json(raw)["model"] == gateway.MOCK_MODEL


def test_mock_mode_auth_and_completion(gateway_factory):
    server = gateway_factory()
    for token in (None, "wrong-token"):
        status, _, raw = _request(server, body=_chat_body(), token=token)
        assert status == 401
        payload = _json(raw)
        assert payload["error"]["type"] == "authentication_error"

    status, _, raw = _request(server, body=_chat_body())
    assert status == 200
    payload = _json(raw)
    assert payload["model"] == "mock-gateway"
    assert payload["choices"][0]["message"]["content"].startswith("managed-gateway mock response")


def test_wrong_token_does_not_reach_upstream(upstream_factory, gateway_factory):
    upstream = upstream_factory()
    upstream.queue(200, '{"choices":[{"message":{"content":"should not happen"}}]}')
    server = gateway_factory(upstream_base_url=_upstream_url(upstream), upstream_api_key="vendor-key")
    for token in (None, "wrong-token"):
        status, _, raw = _request(server, body=_chat_body(), token=token)
        assert status == 401
        assert "should not happen" not in raw.decode("utf-8")
    assert upstream.requests == []


def test_upstream_forwards_with_vendor_key_only(upstream_factory, gateway_factory):
    upstream = upstream_factory()
    upstream.queue(200, '{"choices":[{"message":{"content":"from-upstream"}}]}')
    server = gateway_factory(
        upstream_base_url=_upstream_url(upstream),
        upstream_api_key="vendor-key",
        upstream_model="forced-model",
        product_token="product-token-secret",
    )
    status, _, raw = _request(server, body=_chat_body(), token="product-token-secret")
    assert status == 200
    assert _json(raw)["choices"][0]["message"]["content"] == "from-upstream"

    assert len(upstream.requests) == 1
    request = upstream.requests[0]
    assert request["path"] == "/v1/chat/completions"
    assert request["headers"]["authorization"] == "Bearer vendor-key"
    flat_headers = json.dumps(request["headers"], ensure_ascii=False)
    assert "product-token-secret" not in flat_headers
    forwarded = json.loads(request["body"].decode("utf-8"))
    assert forwarded["model"] == "forced-model"
    assert forwarded["messages"] == [{"role": "user", "content": "hello"}]


def test_upstream_without_key_sends_no_authorization(upstream_factory, gateway_factory):
    upstream = upstream_factory()
    upstream.queue(200, '{"choices":[{"message":{"content":"ok"}}]}')
    server = gateway_factory(upstream_base_url=_upstream_url(upstream), product_token="product-token-secret")
    status, _, _ = _request(server, body=_chat_body(), token="product-token-secret")
    assert status == 200
    request = upstream.requests[0]
    assert "authorization" not in request["headers"]
    assert "product-token-secret" not in json.dumps(request["headers"], ensure_ascii=False)


def test_redacts_raw_and_json_escaped_key_and_whitelists_headers(upstream_factory, gateway_factory):
    secret = 'sk-"quoted"\\slash'
    escaped = json.dumps(secret)[1:-1]
    assert secret != escaped
    upstream = upstream_factory()
    body = json.dumps({"raw": secret, "escaped_as_text": escaped}) + f"\ntext {secret} / {escaped}\n"
    upstream.queue(
        200,
        body,
        {
            "Content-Type": f"application/json; note={secret}",
            "X-Upstream-Secret": secret,
            "Set-Cookie": f"session={secret}",
        },
    )
    server = gateway_factory(upstream_base_url=_upstream_url(upstream), upstream_api_key=secret)
    status, headers, raw = _request(server, body=_chat_body())
    assert status == 200
    text = raw.decode("utf-8")
    assert secret not in text
    assert escaped not in text
    assert "***" in text
    assert "x-upstream-secret" not in headers
    assert "set-cookie" not in headers
    assert secret not in headers["content-type"]
    assert escaped not in headers["content-type"]
    assert "application/json" in headers["content-type"]


def test_redacts_unicode_escaped_key_in_json_response(upstream_factory, gateway_factory):
    secret = "vendor-key"
    escaped = b'{"key":"\\u0076endor-key","nested":{"value":"\\u0076endor-key"},"count":1}'
    upstream = upstream_factory()
    upstream.queue(200, escaped, {"Content-Type": "application/json"})
    server = gateway_factory(upstream_base_url=_upstream_url(upstream), upstream_api_key=secret)
    status, _, raw = _request(server, body=_chat_body())
    assert status == 200
    payload = _json(raw)
    assert payload == {"key": "***", "nested": {"value": "***"}, "count": 1}
    assert secret not in raw.decode("utf-8")
    assert "u0076" not in raw.decode("utf-8")


@pytest.mark.parametrize("upstream_status", [400, 429, 500])
def test_upstream_error_returns_generic_body(upstream_factory, gateway_factory, upstream_status):
    secret = "vendor-key-secret"
    upstream = upstream_factory()
    upstream.queue(
        upstream_status,
        f"upstream detail {secret} boom",
        {"Content-Type": "text/plain", "X-Upstream-Secret": secret},
    )
    server = gateway_factory(upstream_base_url=_upstream_url(upstream), upstream_api_key=secret)
    status, headers, raw = _request(server, body=_chat_body())
    assert status == upstream_status
    text = raw.decode("utf-8")
    assert "upstream detail" not in text
    assert secret not in text
    assert _json(raw)["error"]["type"] == "upstream_error"
    assert "x-upstream-secret" not in headers


def test_redirect_refused_and_target_not_contacted(upstream_factory, gateway_factory):
    target = upstream_factory()
    target.queue(200, "target should never be called")
    redirector = upstream_factory()
    redirector.queue(302, "redirecting", {"Location": f"http://127.0.0.1:{target.server_port}/stolen"})
    server = gateway_factory(upstream_base_url=_upstream_url(redirector), upstream_api_key="vendor-key")
    status, _, raw = _request(server, body=_chat_body())
    assert status == 502
    assert _json(raw)["error"]["message"] == "upstream redirect refused"
    assert len(redirector.requests) == 1
    assert target.requests == []


def test_request_limit_returns_413(gateway_factory, monkeypatch):
    monkeypatch.setattr(gateway, "MAX_REQUEST_BYTES", 64)
    server = gateway_factory()
    status, _, raw = _request(server, body=_chat_body(content="x" * 200))
    assert status == 413
    assert _json(raw)["error"]["type"] == "payload_too_large"


def test_upstream_response_limit(upstream_factory, gateway_factory, monkeypatch):
    monkeypatch.setattr(gateway, "MAX_UPSTREAM_BYTES", 64)
    upstream = upstream_factory()
    upstream.queue(200, "x" * 500, {"Content-Type": "application/json"})
    server = gateway_factory(upstream_base_url=_upstream_url(upstream), upstream_api_key="vendor-key")
    status, _, raw = _request(server, body=_chat_body())
    assert status == 502
    payload = _json(raw)
    assert payload["error"]["type"] == "upstream_error"
    assert "x" * 100 not in raw.decode("utf-8")


def test_methods_paths_and_bad_requests(gateway_factory):
    server = gateway_factory()
    for method in ("GET", "OPTIONS", "TRACE"):
        status, headers, raw = _request(server, method=method, body=None)
        assert status == 405
        assert headers["allow"] == "POST"
        assert _json(raw)["error"]["type"] == "method_not_allowed"

    status, _, raw = _request(server, path="/unknown", body=_chat_body())
    assert status == 404
    assert _json(raw)["error"]["type"] == "not_found"

    for bad_body in (b"{broken", b"{}", json.dumps({"messages": []}).encode("utf-8")):
        status, _, raw = _request(server, body=bad_body)
        assert status == 400
        assert _json(raw)["error"]["type"] == "invalid_request_error"


def test_stream_true_rejected_in_mock_and_upstream(upstream_factory, gateway_factory):
    mock_server = gateway_factory()
    status, _, raw = _request(mock_server, body=_chat_body(stream=True))
    assert status == 400
    assert "stream=true" in _json(raw)["error"]["message"]

    upstream = upstream_factory()
    upstream.queue(200, '{"choices":[{"message":{"content":"must not happen"}}]}')
    upstream_server = gateway_factory(upstream_base_url=_upstream_url(upstream), upstream_api_key="vendor-key")
    status, _, raw = _request(upstream_server, body=_chat_body(stream=True))
    assert status == 400
    assert "stream=true" in _json(raw)["error"]["message"]
    assert upstream.requests == []


def test_redacts_unicode_escaped_key_even_with_lone_surrogate():
    payload = b'{"bad":"\\ud800","key":"\\u0076endor-key"}'
    out = gateway._redact_payload(payload, "vendor-key")
    text = out.decode("utf-8")
    assert "vendor-key" not in text
    assert "u0076" not in text
    assert json.loads(text)["key"] == "***"
