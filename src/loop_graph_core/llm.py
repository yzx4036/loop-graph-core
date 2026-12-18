"""LLM 接入：结构化协议 + mock + 真实 transport（OpenAI 兼容 / Anthropic）。

分两层：

1. **结构化协议（`LLM`）**：`complete(node_name, request, case_id=...) -> dict`。
   节点只依赖它；`complete_structured` 负责 schema 校验与「带错误重问」。
2. **文本 transport（`ChatLLM`）**：`complete(system, user, json_mode=...) -> str`。
   `OpenAICompatLLM` / `AnthropicLLM` 用 urllib 直连（无 SDK），带错误分类、
   指数退避重试与 `Retry-After` 支持；`StructuredChatAdapter` 把 transport 适配回
   结构化协议（请求序列化成 JSON、回复解析成 JSON 对象）。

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
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, TypeVar

T = TypeVar("T")

#: 支持的 provider 名。
PROVIDERS = ("mock", "openai-compatible", "anthropic")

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


class LLMConfigError(ValueError):
    """provider 名非法或缺少必需配置（如非 mock 缺 API key）。"""


class ProviderNotImplementedError(RuntimeError):
    """该 provider 的 `complete()` 未实现（保留给选择不使用 transport 的下游）。"""


class NodeOutputError(RuntimeError):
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
    """从环境变量映射解析配置；默认 mock，非法值或非 mock 缺 key 抛 `LLMConfigError`。"""
    names = env_names(prefix)
    provider = env.get(names["provider"]) or "mock"
    if provider not in PROVIDERS:
        raise LLMConfigError(f"非法 provider：{provider!r}，合法值 {PROVIDERS}")

    config = LLMConfig(
        provider=provider,
        base_url=env.get(names["base_url"]) or None,
        api_key=env.get(names["api_key"]) or None,
        model=env.get(names["model"]) or None,
    )
    if config.provider != "mock" and not config.api_key:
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


# --------------------------------------------------------------------------- #
# 文本 transport：错误分类、重试
# --------------------------------------------------------------------------- #


class ChatLLM(Protocol):
    """文本 transport 契约：system + user → 文本回复（json_mode 提示只输出 JSON）。"""

    def complete(self, system: str, user: str, *, json_mode: bool = False) -> str: ...


class LLMError(RuntimeError):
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


def _env_number(name: str, default: Any, cast: Callable[[str], Any]) -> Any:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = cast(raw)
    except ValueError:
        return default
    if isinstance(value, float) and not math.isfinite(value):
        return default
    return value if value >= 0 else default


def finite_timeout(value: Any, default: float = DEFAULT_LLM_TIMEOUT) -> float:
    """只接受有限非负数；其余回落到缺省。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) and number >= 0 else default


def llm_timeout(prefix: str = DEFAULT_ENV_PREFIX) -> float:
    """从环境变量读单次请求超时（秒）。"""
    return float(_env_number(env_names(prefix)["timeout"], DEFAULT_LLM_TIMEOUT, float))


def llm_max_retries(prefix: str = DEFAULT_ENV_PREFIX) -> int:
    """从环境变量读瞬时错误重试次数。"""
    return int(_env_number(env_names(prefix)["max_retries"], DEFAULT_LLM_MAX_RETRIES, int))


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


def post_json_with_retry(
    request: urllib.request.Request,
    timeout: float,
    *,
    provider: str,
    decoder: Callable[[bytes], str],
    max_retries: int | None = None,
) -> str:
    """发送请求并解码响应；瞬时错误按指数退避重试。

    只重试 `LLMTransientError`（超时 / 连接重置 / 429 / 5xx，次数取参数或
    `*_MAX_RETRIES`，缺省 2）；永久错误（400/401/403/404/422）与畸形响应立即失败。
    """
    retries = llm_max_retries() if max_retries is None else max(0, int(max_retries))
    timeout = finite_timeout(timeout)
    attempt = 0
    while True:
        attempt += 1
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                body = exc.read()  # HTTPError 是文件对象：先读再关
            except Exception:  # noqa: BLE001 - body 仅作诊断
                body = b""
            retry_after = (exc.headers or {}).get("Retry-After")
            exc.close()
            error_cls = classify_status(status)
            detail = body[:300].decode("utf-8", "replace") or str(exc.reason)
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
        else:
            try:
                return decoder(raw)
            except LLMResponseError as exc:
                _annotate(exc, provider, attempt)
                raise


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

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = DEFAULT_LLM_TIMEOUT,
        max_retries: int | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        # None = 由 post_json_with_retry 按环境变量解析（缺省前缀 LOOP_LLM）。
        self.max_retries = max_retries

    def complete(self, system: str, user: str, *, json_mode: bool = False) -> str:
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
        request = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        return post_json_with_retry(
            request,
            self.timeout,
            provider=self.name,
            decoder=_decode_openai,
            max_retries=self.max_retries,
        )


class AnthropicLLM:
    """Anthropic Messages API（urllib 直连）。"""

    name = "anthropic"

    def __init__(
        self,
        api_key: str,
        model: str,
        timeout: float = DEFAULT_LLM_TIMEOUT,
        base_url: str = ANTHROPIC_BASE_URL,
        max_retries: int | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries

    def complete(self, system: str, user: str, *, json_mode: bool = False) -> str:
        del json_mode  # Messages API 没有 response_format；JSON 由提示词约束
        body = {
            "model": self.model,
            "max_tokens": 4096,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        request = urllib.request.Request(
            f"{self.base_url}/v1/messages",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            },
            method="POST",
        )
        return post_json_with_retry(
            request,
            self.timeout,
            provider=self.name,
            decoder=_decode_anthropic,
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
    未知 provider 抛 `LLMConfigError`。
    """
    source = os.environ if env is None else env
    names = env_names(prefix)
    provider = (source.get(names["provider"]) or "").strip().lower()
    api_key = (source.get(names["api_key"]) or "").strip()
    timeout = finite_timeout(source.get(names["timeout"]))
    max_retries = llm_max_retries(prefix)
    if not provider:
        provider = "openai-compatible" if api_key else "mock"
    if provider == "mock":
        return MockChatLLM()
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
    其余 provider 返回「文本 transport + 结构化适配器」（chat 可显式注入，缺省读环境）。"""
    if config.provider == "mock":
        return MockLLM(mock_responses or {})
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
