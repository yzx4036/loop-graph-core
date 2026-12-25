"""LLM 接入：结构化协议 + mock + 真实 transport（OpenAI 兼容 / Anthropic）+ `none`（显式禁用）。

分两层：

1. **结构化协议（`LLM`）**：`complete(node_name, request, case_id=...) -> dict`。
   节点只依赖它；`complete_structured` 负责 schema 校验与「带错误重问」。
2. **文本 transport（`ChatLLM`）**：`complete(system, user, json_mode=...) -> str`。
   `OpenAICompatLLM` / `AnthropicLLM` 用 urllib 直连（无 SDK），带错误分类、
   指数退避重试与 `Retry-After` 支持；`StructuredChatAdapter` 把 transport 适配回
   结构化协议（请求序列化成 JSON、回复解析成 JSON 对象）。

`provider` 与部署模式：

- `none`（别名 `disabled`）：显式禁用 LLM——`DisabledLLM` / `DisabledChatLLM`
  的 `complete()` / `stream()` 立即抛 `ProviderNotImplementedError`，无需 API key。
- `mock`：夹具 mock，永远不联网。
- `openai-compatible` 指向本地模型（Ollama / LM Studio / vLLM）：本地无订阅。
- `openai-compatible` / `anthropic`：把 core 部署在服务端进程并指向自有网关或官方端点时，
  可避免把供应商 API key 下发到用户端；这是部署方式，不是 provider 保证（core 不区分
  客户端 / 服务端，`chat_from_env` 会读取当前进程环境并把 key 放进请求认证头）。

配置：

- 前缀可参数化（`DEFAULT_ENV_PREFIX = "LOOP_LLM"`）：`_PROVIDER` / `_BASE_URL` /
  `_API_KEY` / `_MODEL` / `_TIMEOUT` / `_MAX_RETRIES`；下游可传自己的前缀
  （如 `GDW_LLM` / `BUGFIX_LLM`）。
- `load_env` 读取项目根的 `.env`（不覆盖已有环境变量）。

来源：结构化协议、mock 与重问策略提取自 game-design-workbench `llm.py`；
真实 transport、错误分类与重试提取自 bugfix-loop `llm.py`。
"""

from __future__ import annotations

import copy
import http.client
import json
import math
import os
import random
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TypeVar

from .errors import ConfigFailure, ExecutionFailure, ExternalServiceFailure
from .observability import safe_count, safe_observe, span
from .redact import redact_secrets

T = TypeVar("T")

#: 支持的 provider 名（`disabled` 为 `none` 的别名，不在元组里）。
PROVIDERS = ("mock", "none", "openai-compatible", "anthropic")


def _normalize_provider(value: str | None) -> str:
    """provider 名归一化：去首尾空白、转小写，并把别名 `disabled` 归一为 `none`。"""
    provider = (value or "").strip().lower()
    return "none" if provider == "disabled" else provider

#: 缺省环境变量前缀（下游可参数化）。
DEFAULT_ENV_PREFIX = "LOOP_LLM"

#: 缺省 LLM 请求超时（秒）与重试次数。
DEFAULT_LLM_TIMEOUT = 120.0
DEFAULT_LLM_MAX_RETRIES = 2

#: 值得重试的 HTTP 状态（限流 / 上游抖动）。
_TRANSIENT_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
#: 重试也修不好的状态（参数 / 认证 / 路由）。
_PERMANENT_STATUSES = frozenset({400, 401, 403, 404, 422})

#: 间接层：测试可替换 sleep，避免真的等待。
_sleep = time.sleep

#: 单次响应的读取上限（SSE 与整体读取都算）：恶意/失控服务端不得吃光内存。
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
#: 单个 SSE 事件的 data 上限（字符）：分隔符也计入，超长立刻中止（G08）。
MAX_SSE_EVENT_CHARS = 1_000_000
#: 单条 SSE 原始行的上限（字节）：有界行读取按它中止（M4）。
MAX_SSE_LINE_BYTES = 1_000_000
#: 有界行读取的块大小（字节）。
_SSE_CHUNK_BYTES = 64 * 1024


def _bounded_lines(response: Any, limit: int | None = None) -> Iterator[bytes]:
    """把响应拆成有界的行：边读边计数，单行或总量超限即中止（M4）。

    有 `read(n)` 的流按块读取并自己切行（单行在拼成完整行之前就受上限约束）；
    普通可迭代对象逐行读取，仍检查单行长度与总量。
    """
    limit = MAX_RESPONSE_BYTES if limit is None else limit
    reader = getattr(response, "read", None)
    if reader is None:
        total = 0
        for raw in response:
            if len(raw) > MAX_SSE_LINE_BYTES:
                raise LLMResponseError(f"SSE 单行超过 {MAX_SSE_LINE_BYTES} 字节上限")
            total += len(raw)
            if total > limit:
                raise LLMResponseError(f"stream exceeds the {limit}-byte limit")
            yield raw
        return
    buffer = b""
    total = 0
    while True:
        chunk = reader(_SSE_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise LLMResponseError(f"stream exceeds the {limit}-byte limit")
        buffer += chunk
        while True:
            index = buffer.find(b"\n")
            if index < 0:
                break
            line, buffer = buffer[: index + 1], buffer[index + 1 :]
            yield line
        if len(buffer) > MAX_SSE_LINE_BYTES:
            raise LLMResponseError(f"SSE 单行超过 {MAX_SSE_LINE_BYTES} 字节上限")
    if buffer:
        yield buffer

#: Anthropic 官方端点。
ANTHROPIC_BASE_URL = "https://api.anthropic.com"


def env_names(prefix: str = DEFAULT_ENV_PREFIX) -> dict[str, str]:
    """某个前缀下的完整环境变量名表。"""
    return {
        "provider": f"{prefix}_PROVIDER",
        "base_url": f"{prefix}_BASE_URL",
        "api_key": f"{prefix}_API_KEY",
        "model": f"{prefix}_MODEL",
        "timeout": f"{prefix}_TIMEOUT",
        "max_retries": f"{prefix}_MAX_RETRIES",
    }


# 兼容旧名（提取自 GDW 时的常量）：等价于 LOOP_LLM 前缀。
ENV_PROVIDER = env_names()["provider"]
ENV_BASE_URL = env_names()["base_url"]
ENV_API_KEY = env_names()["api_key"]
ENV_MODEL = env_names()["model"]


def _disabled_message(prefix: str = DEFAULT_ENV_PREFIX) -> str:
    """`provider=none` 的可操作错误消息（点明如何启用）。"""
    names = env_names(prefix)
    return (
        "provider 'none'：本部署未启用 LLM（显式禁用）；"
        f"如需启用请配置 {names['provider']} 与 {names['api_key']}"
    )


# --------------------------------------------------------------------------- #
# 结构化协议
# --------------------------------------------------------------------------- #


class LLM(Protocol):
    """节点依赖注入的最小 LLM 契约：只需 `complete`（结构化请求 → 结构化响应）。"""

    def complete(
        self,
        node_name: str,
        request: Mapping[str, Any],
        *,
        case_id: str | None = None,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class LLMConfig:
    """provider 配置（不可变）。"""

    provider: str
    base_url: str | None = None
    # repr=False：密钥不得随 repr / 日志 / 异常信息泄漏。
    api_key: str | None = field(default=None, repr=False)
    model: str | None = None


class LLMConfigError(ValueError, ConfigFailure):
    """provider 名非法或缺少必需配置（如非 mock 缺 API key）。"""


class ProviderNotImplementedError(RuntimeError, ConfigFailure):
    """该 provider 的 `complete()` 未实现（保留给选择不使用 transport 的下游）。"""


class NodeOutputError(RuntimeError, ExecutionFailure):
    """节点输出不符合契约（LLM 结构化输出缺键 / 类型错 / 校验失败）。"""


#: 重问请求里携带的校验错误字段名。
VALIDATION_ERROR_KEY = "validation_error"
#: 写进重问请求的校验错误文本上限。
MAX_VALIDATION_ERROR = 500


def complete_structured(
    llm: LLM,
    node_name: str,
    request: Mapping[str, Any],
    validate: Callable[[dict[str, Any]], T],
    *,
    case_id: str | None = None,
    max_retries: int = 1,
) -> T:
    """调 LLM 并校验结构化输出；失败带校验错误重问，仍失败抛 `NodeOutputError`。

    - 每次失败把 `validation_error`（≤500 字）并入原请求再问一次（最多 `max_retries` 次）；
    - 成功返回 `validate(response)` 的结果，畸形输出不会被返回、也不会进入 state；
    - `validate` 只用 `NodeOutputError` 表达「输出不合法」，其他异常原样上抛。
    """
    if max_retries < 0:
        raise ValueError(f"max_retries 必须是非负整数：{max_retries}")
    base_request = dict(request)
    last_error: NodeOutputError | None = None
    for attempt in range(max_retries + 1):
        ask = base_request
        if attempt > 0:
            ask = {**base_request, VALIDATION_ERROR_KEY: str(last_error)[:MAX_VALIDATION_ERROR]}
        response = llm.complete(node_name, ask, case_id=case_id)
        try:
            return validate(response)
        except NodeOutputError as exc:
            last_error = exc
    raise NodeOutputError(
        f"{node_name} 结构化输出校验失败（已重问 {max_retries} 次）：{last_error}"
    ) from last_error


def load_config(env: Mapping[str, str], *, prefix: str = DEFAULT_ENV_PREFIX) -> LLMConfig:
    """从环境变量映射解析配置；默认 mock，非法值或非 mock/none 缺 key 抛 `LLMConfigError`。

    `provider=none`（或别名 `disabled`，归一为 `none`）合法且不要求 api_key。
    provider 名统一经 `_normalize_provider`（strip + lower + 别名）归一。
    """
    names = env_names(prefix)
    raw_provider = env.get(names["provider"])
    provider = _normalize_provider(raw_provider) or "mock"
    if provider not in PROVIDERS:
        raise LLMConfigError(f"非法 provider：{raw_provider!r}，合法值 {PROVIDERS}")

    config = LLMConfig(
        provider=provider,
        base_url=env.get(names["base_url"]) or None,
        api_key=env.get(names["api_key"]) or None,
        model=env.get(names["model"]) or None,
    )
    if config.provider not in ("mock", "none") and not config.api_key:
        raise LLMConfigError(f"provider {config.provider!r} 缺少 {names['api_key']}")
    return config


class MockLLM:
    """结构化 mock：按 `(node_name, case_id)` 返回夹具，永远不联网。

    `responses` 由调用方注入（本包不内置业务夹具）；`case_id` 可由调用方
    显式传入，否则取自 `request["case_id"]`，再缺省为 `"default"`；
    `request` 里的提示词文本不参与查表。返回深拷贝，调用方改不动夹具。
    """

    def __init__(self, responses: Mapping[str, Mapping[str, Any]]) -> None:
        self._responses = copy.deepcopy(dict(responses))

    def complete(
        self,
        node_name: str,
        request: Mapping[str, Any],
        *,
        case_id: str | None = None,
    ) -> dict[str, Any]:
        resolved_case = case_id if case_id is not None else request.get("case_id", "default")
        if resolved_case is None:
            raise KeyError(f"mock 缺少 case_id（node={node_name!r}）")
        try:
            response = self._responses[node_name][resolved_case]
        except KeyError:
            raise KeyError(f"mock 无响应：node={node_name!r}, case_id={resolved_case!r}") from None
        return copy.deepcopy(response)


@dataclass(frozen=True)
class UnimplementedLLM:
    """占位：配置合法，但故意不实现网络调用（下游可保留作显式失败）。"""

    provider: str

    def complete(
        self,
        node_name: str,
        request: Mapping[str, Any],
        *,
        case_id: str | None = None,
    ) -> dict[str, Any]:
        del node_name, request, case_id
        raise ProviderNotImplementedError(f"provider {self.provider!r} 的 complete() 未实现")


@dataclass(frozen=True)
class DisabledLLM:
    """显式禁用 LLM 的结构化占位：任何调用立即失败，绝不联网。"""

    provider: str = "none"
    prefix: str = DEFAULT_ENV_PREFIX

    def complete(
        self,
        node_name: str,
        request: Mapping[str, Any],
        *,
        case_id: str | None = None,
    ) -> dict[str, Any]:
        del node_name, request, case_id
        raise ProviderNotImplementedError(_disabled_message(self.prefix))


# --------------------------------------------------------------------------- #
# 文本 transport：错误分类、重试
# --------------------------------------------------------------------------- #


class ChatLLM(Protocol):
    """文本 transport 契约：system + user → 文本回复（json_mode 提示只输出 JSON）。"""

    def complete(self, system: str, user: str, *, json_mode: bool = False) -> str: ...


class LLMError(RuntimeError, ExternalServiceFailure):
    """LLM transport / 响应失败的基类。"""

    def __init__(
        self,
        message: str,
        *,
        provider: str | None = None,
        status: int | None = None,
        attempts: int | None = None,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.status = status
        self.attempts = attempts


class LLMTransientError(LLMError):
    """可重试失败：超时、连接重置、429 或 5xx。"""


class LLMPermanentError(LLMError):
    """不可重试失败：参数错、认证失败、未知路由等。"""


class LLMResponseError(LLMError):
    """服务端有响应，但载荷不是期望的形状。"""


def _env_number(
    name: str, default: Any, cast: Callable[[str], Any], *, env: Mapping[str, str] | None = None
) -> Any:
    """读配置数字：未设置用缺省；**显式设置但非法 → `LLMConfigError`**（不静默回落，G11）。

    `env` 给定则只看它（`chat_from_env(env=...)` 的全部配置都来自同一来源）；
    None 时读 `os.environ`。
    """
    source = os.environ if env is None else env
    raw = (source.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = cast(raw)
    except ValueError:
        raise LLMConfigError(f"{name} 非法：{raw!r}（需要数字）") from None
    if isinstance(value, float) and not math.isfinite(value):
        raise LLMConfigError(f"{name} 非法：{raw!r}（需要有限数值）")
    if value < 0:
        raise LLMConfigError(f"{name} 非法：{raw!r}（需要非负数）")
    return value


def finite_timeout(value: Any, default: float = DEFAULT_LLM_TIMEOUT) -> float:
    """只接受有限非负数；其余回落到缺省。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) and number >= 0 else default


def llm_timeout(prefix: str = DEFAULT_ENV_PREFIX, *, env: Mapping[str, str] | None = None) -> float:
    """从环境变量读单次请求超时（秒）；显式设置但非法时抛 `LLMConfigError`。"""
    return float(_env_number(env_names(prefix)["timeout"], DEFAULT_LLM_TIMEOUT, float, env=env))


def llm_max_retries(prefix: str = DEFAULT_ENV_PREFIX, *, env: Mapping[str, str] | None = None) -> int:
    """从环境变量读瞬时错误重试次数；显式设置但非法时抛 `LLMConfigError`。"""
    return int(_env_number(env_names(prefix)["max_retries"], DEFAULT_LLM_MAX_RETRIES, int, env=env))


def backoff_delay(attempt: int, retry_after: str | None = None) -> float:
    """下一次尝试前的等待秒数（attempt 从 1 起）。"""
    if retry_after:
        try:
            seconds = float(retry_after)
        except ValueError:
            seconds = None
        if seconds is not None:
            return max(0.0, min(8.0, seconds))
    return min(8.0, 0.5 * 2**attempt) + random.uniform(0.0, 0.1)


def classify_status(status: int) -> type[LLMError]:
    """只有文档化的瞬时状态才重试；其余快速失败。"""
    if status in _TRANSIENT_STATUSES:
        return LLMTransientError
    return LLMPermanentError


def _annotate(exc: LLMError, provider: str, attempt: int) -> None:
    if exc.provider is None:
        exc.provider = provider
    if exc.attempts is None:
        exc.attempts = attempt


def _read_limited(response: Any, limit: int | None = None) -> bytes:
    """读取响应体，超过上限即 `LLMResponseError`（绝不无限读）。"""
    cap = MAX_RESPONSE_BYTES if limit is None else limit
    data = response.read(cap + 1)
    if len(data) > cap:
        raise LLMResponseError(f"response exceeds the {cap}-byte limit")
    return data


def _open_with_retry(
    request: urllib.request.Request,
    timeout: float,
    *,
    provider: str,
    max_retries: int | None = None,
    consume: Callable[[Any], Any] | None = None,
) -> tuple[Any, int]:
    """打开请求并可选地读取；瞬时错误按指数退避重试。返回 `(结果, attempts)`。

    `consume` 在重试循环内执行：连接在读完响应体之前断掉时按瞬时错误重试
    （与重试前「urlopen + read 在同一个 try 里」的既有行为一致）。
    只重试可重试失败（超时 / 连接重置 / 429 / 5xx，次数取参数或 `*_MAX_RETRIES`，
    缺省 2）；永久错误（400/401/403/404/422）立即失败。
    """
    retries = llm_max_retries() if max_retries is None else max(0, int(max_retries))
    timeout = finite_timeout(timeout)
    attempt = 0
    while True:
        attempt += 1
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
            if consume is None:
                return response, attempt
            with response:
                return consume(response), attempt
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                body = exc.read(4096)  # HTTPError 是文件对象：先读再关；只留诊断所需
            except Exception:  # noqa: BLE001 - body 仅作诊断
                body = b""
            headers = exc.headers
            retry_after = headers.get("Retry-After") if headers is not None else None
            exc.close()
            error_cls = classify_status(status)
            detail = redact_secrets(
                body[:300].decode("utf-8", "replace") or str(exc.reason), limit=300
            )
            message = f"{provider}: HTTP {status}: {detail}"
            if error_cls is LLMPermanentError or attempt > retries:
                raise error_cls(message, provider=provider, status=status, attempts=attempt) from None
            _sleep(backoff_delay(attempt, retry_after))
        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError,
            http.client.HTTPException,
        ) as exc:
            reason = getattr(exc, "reason", exc)
            if attempt > retries:
                raise LLMTransientError(
                    f"{provider}: request failed after {attempt} attempt(s): {reason}",
                    provider=provider,
                    attempts=attempt,
                ) from exc
            _sleep(backoff_delay(attempt))
        except LLMError as exc:
            _annotate(exc, provider, attempt)
            raise


def post_json_with_retry(
    request: urllib.request.Request,
    timeout: float,
    *,
    provider: str,
    decoder: Callable[[bytes], str],
    max_retries: int | None = None,
) -> str:
    """发送请求并解码响应；瞬时错误按指数退避重试。

    只重试 `LLMTransientError`（超时 / 连接重置 / 429 / 5xx）；永久错误与畸形响应
    立即失败（解码失败不重试：同一响应重放也不会变对）。
    """
    started = time.perf_counter()
    attempts = 0
    with span("llm.complete", provider=provider):
        try:
            raw, attempts = _open_with_retry(
                request,
                timeout,
                provider=provider,
                max_retries=max_retries,
                consume=_read_limited,
            )
            try:
                return decoder(raw)
            except LLMResponseError as exc:
                _annotate(exc, provider, attempts)
                raise
        except LLMError as exc:
            attempts = attempts or (exc.attempts or 0)
            raise
        finally:
            safe_observe(
                "llm.complete.duration_ms",
                (time.perf_counter() - started) * 1000.0,
                provider=provider,
            )
            safe_count("llm.complete", provider=provider)
            if attempts > 1:
                safe_count("llm.complete.retry", attempts - 1, provider=provider)


class StreamingChatLLM(Protocol):
    """可选的流式 transport：逐块产出文本（非流式 provider 只产出一块）。"""

    def stream(self, system: str, user: str, *, json_mode: bool = False) -> Iterator[str]: ...


def iter_sse(response: Any) -> Iterator[tuple[str | None, str]]:
    """把 SSE 响应解析成 `(event, data)`，按规范在事件边界分发。

    - 空行 = 一个事件结束：同一事件的多行 `data:` 用 `\n` 拼接（SSE 规范）；
    - 注释行（`:` 开头，常用于心跳）忽略；
    - `event:` 字段只在同事件的 data 行之前生效；没有 data 的事件不产出；
    - 单个事件的 data 超过 `MAX_SSE_EVENT_CHARS` 时立刻中止（G08：不无界拼接）。
    """
    event: str | None = None
    data: list[str] = []
    size = 0
    for raw in response:
        if len(raw) > MAX_SSE_LINE_BYTES:
            # 兜底：真正的有界读取在 _bounded_lines；直接喂超长行也在这里中止（M4）。
            raise LLMResponseError(f"SSE 单行超过 {MAX_SSE_LINE_BYTES} 字节上限")
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data, size = None, [], 0
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value.lstrip(" ")
        if field == "event":
            event = value
        elif field == "data":
            # 计入拼接分隔符（每个 data 行至少贡献 1 个换行）：空 data 行也不能绕过上限。
            size += len(value) + 1
            if size > MAX_SSE_EVENT_CHARS:
                raise LLMResponseError(f"SSE 事件超过 {MAX_SSE_EVENT_CHARS} 字符上限")
            data.append(value)
    if data:
        yield event, "\n".join(data)


def _iter_stream(
    response: Any,
    *,
    decode_chunk: Callable[[str | None, str], str | None],
    decode_whole: Callable[[bytes], str],
) -> Iterator[str]:
    """按 Content-Type 分流：SSE 逐块解码；普通响应整体解码后产出一次。"""
    content_type = str(response.headers.get("Content-Type") or "")
    if "text/event-stream" not in content_type.lower():
        text = decode_whole(_read_limited(response))
        if text:
            yield text
        return
    for event, data in iter_sse(_bounded_lines(response)):
        if data == "[DONE]":
            return
        if not data:
            continue
        chunk = decode_chunk(event, data)
        if chunk:
            yield chunk


def _stream_with_retry(
    request: urllib.request.Request,
    timeout: float,
    *,
    provider: str,
    decode_chunk: Callable[[str | None, str], str | None],
    decode_whole: Callable[[bytes], str],
    max_retries: int | None = None,
) -> Iterator[str]:
    """流式请求：只在**首个输出块之前**重试；一旦产出过内容，断流不再重试。

    重试会重放整个请求：首块之后重试可能造成重复输出，因此禁止。
    开流与首块前的断流共用同一重试预算（`*_MAX_RETRIES`，缺省 2）。
    """
    retries = llm_max_retries() if max_retries is None else max(0, int(max_retries))
    started = time.perf_counter()
    attempt = 0
    with span("llm.stream", provider=provider):
        try:
            while True:
                attempt += 1
                yielded = False
                try:
                    response, _ = _open_with_retry(request, timeout, provider=provider, max_retries=0)
                    with response:
                        for chunk in _iter_stream(
                            response, decode_chunk=decode_chunk, decode_whole=decode_whole
                        ):
                            yielded = True
                            yield chunk
                    return
                except (
                    LLMTransientError,
                    urllib.error.URLError,
                    TimeoutError,
                    ConnectionError,
                    http.client.HTTPException,
                ) as exc:
                    if yielded or attempt > retries:
                        raise LLMTransientError(
                            f"{provider}: stream failed after {attempt} attempt(s): {exc}",
                            provider=provider,
                            attempts=attempt,
                        ) from exc
                    _sleep(backoff_delay(attempt))
                except LLMResponseError as exc:
                    _annotate(exc, provider, attempt)
                    raise
        finally:
            safe_observe(
                "llm.stream.duration_ms",
                (time.perf_counter() - started) * 1000.0,
                provider=provider,
            )
            safe_count("llm.stream", provider=provider)
            if attempt > 1:
                safe_count("llm.stream.retry", attempt - 1, provider=provider)


def _decode_openai_stream(data: str) -> str | None:
    """OpenAI 兼容流式块：`choices[0].delta.content`。"""
    try:
        payload = json.loads(data)
    except json.JSONDecodeError as exc:
        raise LLMResponseError(f"openai-compatible: stream chunk is not JSON: {exc}") from exc
    try:
        delta = payload["choices"][0].get("delta") or {}
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMResponseError(
            "openai-compatible: stream chunk is missing choices[0].delta"
        ) from exc
    content = delta.get("content")
    return content if isinstance(content, str) else None


def _decode_anthropic_stream(event: str | None, data: str) -> str | None:
    """Anthropic 流式事件：`content_block_delta.delta.text`。"""
    try:
        payload = json.loads(data)
    except json.JSONDecodeError as exc:
        raise LLMResponseError(f"anthropic: stream chunk is not JSON: {exc}") from exc
    kind = payload.get("type") or event
    if kind == "content_block_delta":
        delta = payload.get("delta") or {}
        text = delta.get("text")
        return text if isinstance(text, str) else None
    if kind == "error":
        message = (payload.get("error") or {}).get("message", "stream error")
        raise LLMResponseError(f"anthropic: {message}")
    return None


def _decode_openai(raw: bytes) -> str:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LLMResponseError(f"openai-compatible: response is not JSON: {exc}") from exc
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise LLMResponseError(
            "openai-compatible: response is missing choices[0].message.content"
        ) from exc
    if not isinstance(content, str):
        raise LLMResponseError("openai-compatible: choices[0].message.content is not a string")
    return content


def _decode_anthropic(raw: bytes) -> str:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LLMResponseError(f"anthropic: response is not JSON: {exc}") from exc
    blocks = data.get("content") if isinstance(data, dict) else None
    if not isinstance(blocks, list) or not blocks:
        raise LLMResponseError("anthropic: response is missing a non-empty content[]")
    parts = []
    for block in blocks:
        if not isinstance(block, dict):
            raise LLMResponseError("anthropic: content[] entries must be objects")
        text = block.get("text")
        if not isinstance(text, str):
            raise LLMResponseError("anthropic: content[].text is missing or not a string")
        parts.append(text)
    return "".join(parts)


# --------------------------------------------------------------------------- #
# provider 实现
# --------------------------------------------------------------------------- #


class OpenAICompatLLM:
    """任意 OpenAI 风格 `/chat/completions` 端点（DeepSeek / DashScope / vLLM / LM Studio…）。"""

    name = "openai-compatible"
    #: 槽位而不是 __dict__：凭据不会被 vars() / json.dumps(vars()) 这类通用导出带出。
    __slots__ = ("_api_key", "base_url", "max_retries", "model", "timeout")

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = DEFAULT_LLM_TIMEOUT,
        max_retries: int | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        # 凭据只放私有字段：repr / vars 不带出，只经只读 property 暴露（S02 数据分类）。
        self._api_key = api_key
        self.model = model
        self.timeout = timeout
        # None = 由 post_json_with_retry 按环境变量解析（缺省前缀 LOOP_LLM）。
        self.max_retries = max_retries

    @property
    def api_key(self) -> str:
        """API key（只读；不参与 repr，也不进 __dict__ / pickle）。"""
        return self._api_key

    def __getstate__(self) -> dict[str, Any]:
        """序列化口径：凭据不进入 pickle 状态（反序列化后需重新构造 transport）。"""
        return {slot: getattr(self, slot) for slot in self.__slots__ if slot != "_api_key"}

    def __setstate__(self, state: Mapping[str, Any]) -> None:
        for slot, value in state.items():
            setattr(self, slot, value)
        self._api_key = ""

    def _request(
        self, system: str, user: str, *, json_mode: bool, stream: bool
    ) -> urllib.request.Request:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0.2,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        if stream:
            body["stream"] = True
        return urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._api_key}",
            },
            method="POST",
        )

    def complete(self, system: str, user: str, *, json_mode: bool = False) -> str:
        return post_json_with_retry(
            self._request(system, user, json_mode=json_mode, stream=False),
            self.timeout,
            provider=self.name,
            decoder=_decode_openai,
            max_retries=self.max_retries,
        )

    def stream(self, system: str, user: str, *, json_mode: bool = False) -> Iterator[str]:
        """流式版本：SSE 逐块产出；非 SSE 响应整体产出一次。"""
        yield from _stream_with_retry(
            self._request(system, user, json_mode=json_mode, stream=True),
            self.timeout,
            provider=self.name,
            decode_chunk=lambda _event, data: _decode_openai_stream(data),
            decode_whole=_decode_openai,
            max_retries=self.max_retries,
        )


class AnthropicLLM:
    """Anthropic Messages API（urllib 直连）。"""

    name = "anthropic"
    #: 槽位而不是 __dict__：凭据不会被通用对象导出带出。
    __slots__ = ("_api_key", "base_url", "max_retries", "model", "timeout")

    def __init__(
        self,
        api_key: str,
        model: str,
        timeout: float = DEFAULT_LLM_TIMEOUT,
        base_url: str = ANTHROPIC_BASE_URL,
        max_retries: int | None = None,
    ) -> None:
        self._api_key = api_key
        self.model = model
        self.timeout = timeout
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries

    @property
    def api_key(self) -> str:
        """API key（只读；不参与 repr，也不进 __dict__ / pickle）。"""
        return self._api_key

    def __getstate__(self) -> dict[str, Any]:
        """序列化口径：凭据不进入 pickle 状态（反序列化后需重新构造 transport）。"""
        return {slot: getattr(self, slot) for slot in self.__slots__ if slot != "_api_key"}

    def __setstate__(self, state: Mapping[str, Any]) -> None:
        for slot, value in state.items():
            setattr(self, slot, value)
        self._api_key = ""

    def _request(self, system: str, user: str, *, stream: bool) -> urllib.request.Request:
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": 4096,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        if stream:
            body["stream"] = True
        return urllib.request.Request(
            f"{self.base_url}/v1/messages",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-api-key": self._api_key,
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )

    def complete(self, system: str, user: str, *, json_mode: bool = False) -> str:
        del json_mode  # Messages API 没有 response_format；JSON 由提示词约束
        return post_json_with_retry(
            self._request(system, user, stream=False),
            self.timeout,
            provider=self.name,
            decoder=_decode_anthropic,
            max_retries=self.max_retries,
        )

    def stream(self, system: str, user: str, *, json_mode: bool = False) -> Iterator[str]:
        """流式版本：SSE 事件逐块产出；非 SSE 响应整体产出一次。"""
        del json_mode
        yield from _stream_with_retry(
            self._request(system, user, stream=True),
            self.timeout,
            provider=self.name,
            decode_chunk=_decode_anthropic_stream,
            decode_whole=_decode_anthropic,
            max_retries=self.max_retries,
        )


class MockChatLLM:
    """文本 mock：按 system 提示里的 `[tag]` 查表，永远不联网。

    `responses` 缺省为空：未命中的 tag 返回 `mock response for [tag]`，
    命中的值是 str 时原样返回、是对象时序列化成 JSON 文本。
    """

    name = "mock"

    def __init__(self, responses: Mapping[str, Any] | None = None) -> None:
        self._responses = copy.deepcopy(dict(responses or {}))

    def complete(self, system: str, user: str, *, json_mode: bool = False) -> str:
        del user, json_mode
        tag = tag_of(system)
        payload = self._responses.get(tag, f"mock response for [{tag}]")
        if isinstance(payload, str):
            return payload
        return json.dumps(payload, ensure_ascii=False)

    def stream(self, system: str, user: str, *, json_mode: bool = False) -> Iterator[str]:
        """非流式 provider 的流式形态：整体作为一块产出。"""
        yield self.complete(system, user, json_mode=json_mode)


class DisabledChatLLM:
    """显式禁用 LLM 的文本 transport：`complete()` / `stream()` 立即失败，绝不联网。"""

    name = "none"

    def __init__(self, prefix: str = DEFAULT_ENV_PREFIX) -> None:
        self._message = _disabled_message(prefix)

    def complete(self, system: str, user: str, *, json_mode: bool = False) -> str:
        del system, user, json_mode
        raise ProviderNotImplementedError(self._message)

    def stream(self, system: str, user: str, *, json_mode: bool = False) -> Iterator[str]:
        del system, user, json_mode
        raise ProviderNotImplementedError(self._message)


def tag_of(system: str) -> str:
    """system 提示开头的 `[tag]`（节点名约定），没有则 `unknown`。"""
    match = re.search(r"\[([a-z_]+)\]", system)
    return match.group(1) if match else "unknown"


def chat_from_env(
    env: Mapping[str, str] | None = None,
    *,
    prefix: str = DEFAULT_ENV_PREFIX,
) -> ChatLLM:
    """按环境变量构造文本 transport。

    provider 缺省：有 API key 时 `openai-compatible`，否则 `mock`。
    显式 `none` / `disabled` 返回 `DisabledChatLLM`（归一为 `none`）；
    未知 provider 抛 `LLMConfigError`。
    """
    source = os.environ if env is None else env
    names = env_names(prefix)
    provider = _normalize_provider(source.get(names["provider"]))
    api_key = (source.get(names["api_key"]) or "").strip()
    # G11：所有配置都读同一个来源（env），非法值显式报错，不静默回落。
    timeout = float(_env_number(names["timeout"], DEFAULT_LLM_TIMEOUT, float, env=source))
    max_retries = llm_max_retries(prefix, env=source)
    if not provider:
        provider = "openai-compatible" if api_key else "mock"
    if provider == "mock":
        return MockChatLLM()
    if provider == "none":
        return DisabledChatLLM(prefix=prefix)
    if provider == "anthropic":
        return AnthropicLLM(
            api_key=api_key or (source.get("ANTHROPIC_API_KEY") or ""),
            model=source.get(names["model"]) or "claude-sonnet-4-5",
            timeout=timeout,
            max_retries=max_retries,
        )
    if provider == "openai-compatible":
        return OpenAICompatLLM(
            base_url=source.get(names["base_url"]) or "https://api.openai.com/v1",
            api_key=api_key or (source.get("OPENAI_API_KEY") or ""),
            model=source.get(names["model"]) or "gpt-4o-mini",
            timeout=timeout,
            max_retries=max_retries,
        )
    raise LLMConfigError(f"未知 {names['provider']}：{provider!r}")


# --------------------------------------------------------------------------- #
# 结构化 ↔ 文本适配
# --------------------------------------------------------------------------- #


def parse_json_object(text: str) -> dict[str, Any]:
    """从 LLM 回复里尽力提取 JSON 对象（去 code fence / 截取首尾花括号）。

    解析失败或顶层不是对象时抛 `LLMResponseError`：畸形输出不得静默变成 `{}`。
    """
    body = (text or "").strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", body, re.DOTALL)
    if fenced:
        body = fenced.group(1)
    elif not body.startswith("{"):
        brace = re.search(r"\{.*\}", body, re.DOTALL)
        if brace:
            body = brace.group(0)
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise LLMResponseError(f"LLM 回复不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise LLMResponseError(f"LLM 回复顶层必须是对象，实际 {type(data).__name__}")
    return data


class StructuredChatAdapter:
    """把文本 transport 适配成结构化 `LLM`：请求/响应用 JSON 承载。

    system 提示 = `[node_name]` + 一句 JSON 约束；user = 请求与 case_id 的 JSON；
    回复经 `parse_json_object` 解析，畸形即 `LLMResponseError`（不进入 state）。
    """

    def __init__(self, chat: ChatLLM) -> None:
        self._chat = chat

    def complete(
        self,
        node_name: str,
        request: Mapping[str, Any],
        *,
        case_id: str | None = None,
    ) -> dict[str, Any]:
        system = f"[{node_name}] Reply with a single JSON object and nothing else."
        user = json.dumps(
            {"request": dict(request), "case_id": case_id},
            ensure_ascii=False,
            default=str,
        )
        return parse_json_object(self._chat.complete(system, user, json_mode=True))


# --------------------------------------------------------------------------- #
# 工厂
# --------------------------------------------------------------------------- #


def build_llm(
    config: LLMConfig,
    *,
    mock_responses: Mapping[str, Mapping[str, Any]] | None = None,
    chat: ChatLLM | None = None,
    prefix: str = DEFAULT_ENV_PREFIX,
) -> LLM:
    """按配置构造 LLM：mock 返回 `MockLLM`（需注入 responses），
    `none` 返回 `DisabledLLM`（显式禁用），
    其余 provider 返回「文本 transport + 结构化适配器」（chat 可显式注入，缺省读环境）。

    provider 名与 `load_config` / `chat_from_env` 共用 `_normalize_provider`；
    显式 `none` / `disabled` 优先于注入的 `chat`（禁用即绝不调用 transport）。
    """
    provider = _normalize_provider(config.provider) or "mock"
    if provider not in PROVIDERS:
        raise LLMConfigError(f"非法 provider：{config.provider!r}，合法值 {PROVIDERS}")
    if provider == "mock":
        return MockLLM(mock_responses or {})
    if provider == "none":
        return DisabledLLM(prefix=prefix)
    if chat is None:
        chat = chat_from_env(prefix=prefix)
    return StructuredChatAdapter(chat)


def load_env(path: Path | None = None) -> None:
    """把项目根 `.env` 的 KEY=VALUE 读进 os.environ（不覆盖已有值）。"""
    path = path or Path.cwd() / ".env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)
