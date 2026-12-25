"""免订阅托管网关最小原型（stdlib only）。

客户端只持产品 token（`PRODUCT_TOKEN`）；供应商凭据只在本进程的服务端环境变量里：
`UPSTREAM_API_KEY`（或后续接入 `subscription.py` 的订阅登录态）。

运行：
    python examples/managed_gateway/server.py

环境变量：
    GATEWAY_PORT       监听端口（默认 8787，绑定 127.0.0.1）
    PRODUCT_TOKEN      产品 token（默认 demo-product-token 仅本地演示；生产必须配置）
    UPSTREAM_BASE_URL  上游 OpenAI-compatible base_url（如 https://api.openai.com/v1）；
                       未设置时为 mock 模式，不需要任何 key
    UPSTREAM_API_KEY   上游供应商 key（可选；仅服务端使用，不下发客户端、不写日志）
    UPSTREAM_MODEL     转发时覆盖请求体里的 model（可选）

端点：POST /v1/chat/completions（OpenAI chat.completions 最小子集）。
访问日志：只打印方法 / 路径 / 状态码 / 耗时；绝不打印 token、key、header 或请求体。
"""

from __future__ import annotations

import hmac
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

#: 缺省只监听本机回环：最小原型不直接暴露公网（生产由反代 / 网关层接 TLS 与鉴权）。
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787
CHAT_PATH = "/v1/chat/completions"

#: 仅用于本地演示的默认产品 token；生产必须通过 `PRODUCT_TOKEN` 配置强 token。
DEMO_PRODUCT_TOKEN = "demo-product-token"

MOCK_MODEL = "mock-gateway"
MAX_REQUEST_BYTES = 1 * 1024 * 1024
MAX_UPSTREAM_BYTES = 16 * 1024 * 1024
UPSTREAM_TIMEOUT = 60.0


@dataclass(frozen=True)
class GatewayConfig:
    """网关配置：全部来自服务端环境变量（凭据只在服务端）。"""

    port: int = DEFAULT_PORT
    #: 产品 token：客户端用它访问网关；不是上游供应商 key。
    product_token: str = DEMO_PRODUCT_TOKEN
    #: 上游 base_url（如 https://api.openai.com/v1）；None = mock 模式。
    upstream_base_url: str | None = None
    #: 上游供应商凭据（仅服务端使用）。
    upstream_api_key: str | None = None
    upstream_model: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> GatewayConfig:
        source = os.environ if env is None else env
        raw_port = (source.get("GATEWAY_PORT") or "").strip()
        port = DEFAULT_PORT
        if raw_port:
            try:
                port = int(raw_port)
            except ValueError:
                raise ValueError(f"GATEWAY_PORT is not an integer: {raw_port!r}") from None
            if not 0 <= port <= 65535:
                raise ValueError(f"GATEWAY_PORT out of range: {port}")
        product_token = (source.get("PRODUCT_TOKEN") or "").strip() or DEMO_PRODUCT_TOKEN
        raw_upstream = (source.get("UPSTREAM_BASE_URL") or "").strip()
        upstream_base_url: str | None = None
        if raw_upstream:
            parsed = urlsplit(raw_upstream)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError("UPSTREAM_BASE_URL must be an http:// or https:// URL")
            upstream_base_url = raw_upstream.rstrip("/")
        return cls(
            port=port,
            product_token=product_token,
            upstream_base_url=upstream_base_url,
            upstream_api_key=(source.get("UPSTREAM_API_KEY") or "").strip() or None,
            upstream_model=(source.get("UPSTREAM_MODEL") or "").strip() or None,
        )

    @property
    def uses_demo_token(self) -> bool:
        return self.product_token == DEMO_PRODUCT_TOKEN


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """拒绝上游重定向：避免把服务端凭据或请求体带到另一台主机。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "upstream redirect refused", headers, fp)


#: 禁用自动重定向的 opener（仅用于上游转发）。
_UPSTREAM_OPENER = urllib.request.build_opener(_NoRedirect())


def _read_bounded(stream: Any, limit: int) -> bytes:
    """有界读取响应体：超过上限即抛 `ValueError`。"""
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"response exceeds the {limit}-byte limit")
    return data


def _redact_bytes(payload: bytes, secret: str | None) -> bytes:
    """把上游响应体里可能回显的供应商 key 遮蔽掉（不依赖框架，纯 stdlib）。"""
    if not secret:
        return payload
    needle = secret.encode("utf-8")
    if not needle:
        return payload
    return payload.replace(needle, b"***")


def _error_payload(error_type: str, message: str, code: int) -> dict[str, Any]:
    return {"error": {"message": message, "type": error_type, "code": code}}


def _error_json_bytes(error_type: str, message: str, code: int) -> bytes:
    return json.dumps(_error_payload(error_type, message, code), ensure_ascii=False).encode("utf-8")


def _mock_completion() -> dict[str, Any]:
    """无上游配置时的合法 OpenAI chat.completions 响应（keyless demo）。"""
    return {
        "id": f"chatcmpl-{MOCK_MODEL}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": MOCK_MODEL,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": (
                        "managed-gateway mock response: request accepted; "
                        "no upstream configured (provider key never leaves the server)"
                    ),
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


class GatewayServer(ThreadingHTTPServer):
    """带配置的多线程 HTTP 服务。"""

    daemon_threads = True
    allow_reuse_address = True

    gateway_config: GatewayConfig

    def __init__(self, address: tuple[str, int], config: GatewayConfig) -> None:
        self.gateway_config = config
        super().__init__(address, GatewayHandler)


class GatewayHandler(BaseHTTPRequestHandler):
    """最小 OpenAI-compatible 网关 handler：鉴权 + mock / 上游转发。"""

    server_version = "ManagedGatewayDemo/0.1"

    @property
    def _config(self) -> GatewayConfig:
        server = self.server
        if not isinstance(server, GatewayServer):
            raise RuntimeError("gateway handler attached to unexpected server")
        return server.gateway_config

    # -- 方法分发 ---------------------------------------------------------- #

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self._dispatch()

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch()

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch()

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch()

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch()

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._dispatch()

    def _dispatch(self) -> None:
        method = self.command
        path = urlsplit(self.path).path
        started = time.perf_counter()
        self._response_status = 500
        try:
            if path != CHAT_PATH:
                self._send_error_json(404, "not_found", "unknown path")
            elif method != "POST":
                self._send_error_json(
                    405,
                    "method_not_allowed",
                    "only POST is supported",
                    extra_headers={"Allow": "POST"},
                )
            else:
                self._handle_chat()
        except (BrokenPipeError, ConnectionResetError):
            # 客户端提前断开：响应可能已写出，保留当时状态。
            pass
        except Exception:  # noqa: BLE001 - 兜底：绝不把异常原文 / 凭据回给客户端
            try:
                self._send_error_json(500, "internal_error", "internal gateway error")
            except OSError:
                pass
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            self._log_access(method, path, self._response_status, elapsed_ms)

    # -- 业务处理 ---------------------------------------------------------- #

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization")
        if not header:
            return False
        scheme, separator, credential = header.partition(" ")
        if not separator or scheme.lower() != "bearer":
            return False
        token = credential.strip()
        expected = self._config.product_token
        if not token or not expected:
            return False
        return hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))

    def _handle_chat(self) -> int:
        # 鉴权先于请求体解析与上游调用：未授权请求不泄露校验细节、不消耗上游额度。
        if not self._authorized():
            return self._send_error_json(
                401,
                "authentication_error",
                "missing or invalid bearer token",
                extra_headers={"WWW-Authenticate": "Bearer"},
            )
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            return self._send_error_json(400, "invalid_request_error", "Content-Length header is required")
        try:
            length = int(length_header)
        except ValueError:
            return self._send_error_json(400, "invalid_request_error", "invalid Content-Length header")
        if length < 0:
            return self._send_error_json(400, "invalid_request_error", "invalid Content-Length header")
        if length > MAX_REQUEST_BYTES:
            return self._send_error_json(
                413,
                "payload_too_large",
                f"request body exceeds {MAX_REQUEST_BYTES} bytes",
            )
        raw = self.rfile.read(length)
        if len(raw) != length:
            return self._send_error_json(400, "invalid_request_error", "incomplete request body")
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._send_error_json(400, "invalid_request_error", "request body is not valid JSON")
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list) or not body["messages"]:
            return self._send_error_json(
                400,
                "invalid_request_error",
                "request body must be a JSON object with a non-empty messages array",
            )
        config = self._config
        if config.upstream_base_url is None:
            return self._send_json(200, _mock_completion())
        return self._proxy_chat(body, config)

    def _proxy_chat(self, body: dict[str, Any], config: GatewayConfig) -> int:
        upstream_base = config.upstream_base_url
        if upstream_base is None:  # pragma: no cover - 调用方已保证
            return self._send_error_json(502, "upstream_error", "upstream is not configured")
        forwarded = dict(body)
        if config.upstream_model:
            forwarded["model"] = config.upstream_model
        try:
            data = json.dumps(forwarded, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            return self._send_error_json(400, "invalid_request_error", "request body is not JSON-serializable")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if config.upstream_api_key:
            # 只在这里使用供应商 key；客户端的 product token 不转发给上游。
            headers["Authorization"] = f"Bearer {config.upstream_api_key}"
        request = urllib.request.Request(
            f"{upstream_base}/chat/completions",
            data=data,
            headers=headers,
            method="POST",
        )
        try:
            with _UPSTREAM_OPENER.open(request, timeout=UPSTREAM_TIMEOUT) as response:
                status = int(getattr(response, "status", 200) or 200)
                payload = _read_bounded(response, MAX_UPSTREAM_BYTES)
                content_type = response.headers.get("Content-Type") or "application/json"
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            try:
                payload = _read_bounded(exc, MAX_UPSTREAM_BYTES)
                content_type = (exc.headers.get("Content-Type") if exc.headers else None) or "application/json"
            except (OSError, ValueError):
                payload = b""
                content_type = "application/json"
            finally:
                exc.close()
            if 300 <= status < 400:
                return self._send_error_json(502, "upstream_error", "upstream redirect refused")
            if not payload:
                payload = _error_json_bytes("upstream_error", "upstream returned an error", status)
            payload = _redact_bytes(payload, config.upstream_api_key)
            return self._send_raw(status, payload, content_type)
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
            # 不回显异常原文 / URL / header，避免任何凭据或内网信息泄漏。
            return self._send_error_json(502, "upstream_error", "upstream request failed")
        payload = _redact_bytes(payload, config.upstream_api_key)
        return self._send_raw(status, payload, content_type)

    # -- 响应与日志 -------------------------------------------------------- #

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> int:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return self._send_raw(status, body, "application/json; charset=utf-8", extra_headers=extra_headers)

    def _send_error_json(
        self,
        status: int,
        error_type: str,
        message: str,
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> int:
        return self._send_json(
            status,
            _error_payload(error_type, message, status),
            extra_headers=extra_headers,
        )

    def _send_raw(
        self,
        status: int,
        payload: bytes,
        content_type: str,
        *,
        extra_headers: Mapping[str, str] | None = None,
    ) -> int:
        self._response_status = status
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        if extra_headers:
            for name, value in extra_headers.items():
                self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)
        return status

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        """禁用默认访问日志：只由 `_log_access` 输出安全字段。"""
        del code, size

    def log_message(self, fmt: str, *args: object) -> None:
        """禁用默认错误日志（可能附带请求细节）。"""
        del fmt, args

    @staticmethod
    def _log_access(method: str, path: str, status: int, duration_ms: float) -> None:
        """访问日志仅含方法 / 路径 / 状态码 / 耗时。"""
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
        print(f"{stamp} {method} {path} {status} {duration_ms:.1f}ms", file=sys.stderr, flush=True)


def create_server(config: GatewayConfig) -> GatewayServer:
    """按配置创建网关服务（测试可传 `port=0` 拿临时端口）。"""
    return GatewayServer((DEFAULT_HOST, config.port), config)


def main() -> int:
    try:
        config = GatewayConfig.from_env()
    except ValueError as exc:
        print(f"gateway config error: {exc}", file=sys.stderr)
        return 2
    try:
        server = create_server(config)
    except OSError as exc:
        print(
            f"gateway failed to bind {DEFAULT_HOST}:{config.port}: {exc.strerror or exc}",
            file=sys.stderr,
        )
        return 1
    host, port = server.server_address[:2]
    mode = "upstream" if config.upstream_base_url else "mock"
    print(f"managed gateway listening on http://{host}:{port} (mode={mode})", file=sys.stderr, flush=True)
    if config.uses_demo_token:
        print(
            "warning: PRODUCT_TOKEN not set; using the built-in demo token "
            "(local demo only; set PRODUCT_TOKEN in production)",
            file=sys.stderr,
            flush=True,
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
