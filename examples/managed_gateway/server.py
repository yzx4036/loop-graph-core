"""免订阅托管网关最小原型（stdlib only）。

客户端只持产品 token（`PRODUCT_TOKEN`）；供应商凭据只在本进程的服务端环境变量里：
`UPSTREAM_API_KEY`（或后续接入 `subscription.py` 的订阅登录态）。

运行：
    python examples/managed_gateway/server.py

环境变量：
    GATEWAY_PORT       监听端口（默认 8787，绑定 127.0.0.1）
    PRODUCT_TOKEN      产品 token（上游模式必需，缺失、空白或为内置 demo token 均拒绝启动；
                        仅本地 mock 模式允许使用内置 demo token，生产必须配置强 token）
    UPSTREAM_BASE_URL  上游 OpenAI-compatible base_url（如 https://api.openai.com/v1）；
                       未设置时为 mock 模式，不需要任何 key
    UPSTREAM_API_KEY   上游供应商 key（可选；仅服务端使用，不下发客户端、不写日志）
    UPSTREAM_MODEL     转发时覆盖请求体里的 model（可选）

端点：POST /v1/chat/completions（OpenAI chat.completions 最小子集，仅非流式）。
行为边界：
    - 鉴权先于请求体解析与上游调用；未知路径 404、非 POST 方法统一 405 JSON（Allow: POST）；
    - 仅支持非流式：mock 与上游模式都拒绝 `stream: true`（400 JSON）；
    - 上游响应只回传白名单响应头（Content-Type，清洗并脱敏）；上游错误响应只回通用错误体；
    - 响应正文里供应商 key（含 JSON 解码后的字符串值）遮蔽为 `***`；非 JSON 正文按原始 /
      标准 JSON 转义形式字节替换兜底；
    - 限流 / 审计 / 租户钩子 / 订阅凭据上游属于后续设计，不在本原型内。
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
#: 错误响应前尽量排空请求体的读超时（秒）与上限：避免未读请求体导致 TCP RST 冲掉响应。
REQUEST_DRAIN_TIMEOUT_S = 0.2
MIN_REQUEST_DRAIN_BYTES = 64 * 1024
#: 上游响应中允许回传给客户端的 header 白名单（其余全部丢弃）。
FORWARDED_RESPONSE_HEADERS = ("Content-Type",)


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

    def __post_init__(self) -> None:
        token = (self.product_token or "").strip()
        if not token:
            raise ValueError("PRODUCT_TOKEN must not be empty or whitespace")
        # 公开 demo token 只能用于本地 mock 模式：上游模式即便是显式设置也拒绝。
        if self.upstream_base_url is not None and token == DEMO_PRODUCT_TOKEN:
            raise ValueError(
                "PRODUCT_TOKEN must not be the built-in demo token in upstream mode "
                "(demo token is only allowed in mock mode)"
            )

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
        raw_upstream = (source.get("UPSTREAM_BASE_URL") or "").strip()
        upstream_base_url: str | None = None
        if raw_upstream:
            parsed = urlsplit(raw_upstream)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError("UPSTREAM_BASE_URL must be an http:// or https:// URL")
            upstream_base_url = raw_upstream.rstrip("/")
        product_token = (source.get("PRODUCT_TOKEN") or "").strip()
        if not product_token:
            if upstream_base_url is not None:
                raise ValueError(
                    "PRODUCT_TOKEN is required when UPSTREAM_BASE_URL is set "
                    "(default demo token is only allowed in mock mode)"
                )
            product_token = DEMO_PRODUCT_TOKEN
        return cls(
            port=port,
            product_token=product_token,
            upstream_base_url=upstream_base_url,
            upstream_api_key=(source.get("UPSTREAM_API_KEY") or "").strip() or None,
            upstream_model=(source.get("UPSTREAM_MODEL") or "").strip() or None,
        )

    @property
    def uses_demo_token(self) -> bool:
        """是否使用公开的 demo token（仅 mock 模式可行；上游模式已在构造 / from_env 拒绝）。"""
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


def _secret_forms(secret: str) -> tuple[str, ...]:
    """key 的原始文本形式与 JSON 转义形式（去重、长者优先，覆盖 ascii / 非 ascii 转义）。"""
    forms = {secret, json.dumps(secret, ensure_ascii=True)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1]}
    return tuple(sorted((form for form in forms if form), key=len, reverse=True))


def _redact_text(text: str, secret: str | None) -> str:
    """文本脱敏：替换 key 的原始形式与 JSON 转义形式。"""
    if not secret:
        return text
    for form in _secret_forms(secret):
        if form:
            text = text.replace(form, "***")
    return text


def _redact_bytes(payload: bytes, secret: str | None) -> bytes:
    """字节级兜底：替换原始 / 标准 JSON 转义形式的供应商 key。"""
    if not secret:
        return payload
    for form in _secret_forms(secret):
        if not form:
            continue
        needle = form.encode("utf-8")
        payload = payload.replace(needle, b"***")
    return payload


def _redact_json_value(value: Any, secret: str) -> Any:
    """递归脱敏 JSON 结构里的字符串（含键 / 值），保留其余类型。"""
    if isinstance(value, str):
        return value.replace(secret, "***")
    if isinstance(value, list):
        return [_redact_json_value(item, secret) for item in value]
    if isinstance(value, dict):
        return {
            (key.replace(secret, "***") if isinstance(key, str) else key): _redact_json_value(item, secret)
            for key, item in value.items()
        }
    return value


def _redact_payload(payload: bytes, secret: str | None) -> bytes:
    """上游响应正文脱敏：可解析为 UTF-8 JSON 时解码后递归脱敏再序列化；否则字节替换兜底。"""
    if not secret:
        return payload
    try:
        parsed = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _redact_bytes(payload, secret)
    try:
        # ensure_ascii=True：即使 JSON 字符串含孤立 surrogate，重序列化也不会 UTF-8 编码失败。
        return json.dumps(_redact_json_value(parsed, secret), ensure_ascii=True).encode("utf-8")
    except (TypeError, ValueError):
        return _redact_bytes(payload, secret)


def _sanitize_upstream_headers(
    headers: Mapping[str, str] | None, secret: str | None
) -> dict[str, str]:
    """只转发白名单响应头（当前仅 Content-Type），并去除控制字符 / 遮蔽 key。"""
    safe: dict[str, str] = {}
    if headers is None:
        return safe
    for name in FORWARDED_RESPONSE_HEADERS:
        raw_value = headers.get(name)
        if not raw_value:
            continue
        value = str(raw_value).split("\r", 1)[0].split("\n", 1)[0].strip()
        value = _redact_text(value, secret)
        if not value or len(value) > 256 or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            continue
        safe[name] = value
    return safe


def _error_payload(error_type: str, message: str, code: int) -> dict[str, Any]:
    return {"error": {"message": message, "type": error_type, "code": code}}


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

    def do_POST(self) -> None:  # BaseHTTPRequestHandler 约定
        self._dispatch()

    def do_GET(self) -> None:
        self._dispatch()

    def do_PUT(self) -> None:
        self._dispatch()

    def do_PATCH(self) -> None:
        self._dispatch()

    def do_DELETE(self) -> None:
        self._dispatch()

    def do_HEAD(self) -> None:
        self._dispatch()

    def do_OPTIONS(self) -> None:
        self._dispatch()

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """把 BaseHTTPRequestHandler 默认的 501（未知方法）统一转成 405 JSON。"""
        if code == 501:
            self._drain_request_body()
            body = json.dumps(
                _error_payload("method_not_allowed", "only POST is supported", 405),
                ensure_ascii=False,
            ).encode("utf-8")
            try:
                self.send_response(405)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Allow", "POST")
                self.end_headers()
                if getattr(self, "command", None) != "HEAD":
                    self.wfile.write(body)
            except OSError:
                pass
            return
        super().send_error(code, message, explain)

    def _dispatch(self) -> None:
        method = self.command
        path = urlsplit(self.path).path
        started = time.perf_counter()
        self._response_status = 500
        try:
            if path != CHAT_PATH:
                self._drain_request_body()
                self._send_error_json(404, "not_found", "unknown path")
            elif method != "POST":
                self._drain_request_body()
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

    def _drain_request_body(self) -> None:
        """有界排空未读请求体（仅丢弃、不解析），避免 Windows 上 RST 冲掉已写响应。"""
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return
        try:
            length = int(raw_length)
        except ValueError:
            return
        if length <= 0:
            return
        limit = max(MAX_REQUEST_BYTES, MIN_REQUEST_DRAIN_BYTES)
        remaining = min(length, limit)
        try:
            previous_timeout = self.connection.gettimeout()
        except OSError:
            return
        try:
            self.connection.settimeout(REQUEST_DRAIN_TIMEOUT_S)
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 64 * 1024))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass
        finally:
            try:
                self.connection.settimeout(previous_timeout)
            except OSError:
                pass

    def _handle_chat(self) -> int:
        # 鉴权先于请求体解析与上游调用：未授权请求不泄露校验细节、不消耗上游额度。
        if not self._authorized():
            self._drain_request_body()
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
            self._drain_request_body()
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
        if body.get("stream"):
            return self._send_error_json(
                400,
                "invalid_request_error",
                "stream=true is not supported by this gateway prototype",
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
                if not 200 <= status < 300:
                    code = status if 400 <= status < 600 else 502
                    message = (
                        "upstream redirect refused"
                        if 300 <= status < 400
                        else "upstream returned an error"
                    )
                    return self._send_error_json(code, "upstream_error", message)
                payload = _read_bounded(response, MAX_UPSTREAM_BYTES)
                safe_headers = _sanitize_upstream_headers(response.headers, config.upstream_api_key)
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            try:
                exc.close()
            except (OSError, ValueError):
                pass
            if 300 <= status < 400:
                return self._send_error_json(502, "upstream_error", "upstream redirect refused")
            error_status = status if 400 <= status < 600 else 502
            # 上游错误正文不回显：只返回通用错误体（状态码保留以便诊断）。
            return self._send_error_json(error_status, "upstream_error", "upstream returned an error")
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
            # 不回显异常原文 / URL / header，避免任何凭据或内网信息泄漏。
            return self._send_error_json(502, "upstream_error", "upstream request failed")
        payload = _redact_payload(payload, config.upstream_api_key)
        content_type = safe_headers.get("Content-Type", "application/json")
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
            "warning: using the built-in demo PRODUCT_TOKEN "
            "(allowed in mock mode for local demo only; set a strong PRODUCT_TOKEN before exposing)",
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
