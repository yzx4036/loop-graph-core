"""OpenCode 订阅直连：已登录即可经本地 server 跑无状态生成，不导出 key。

下游在 OpenCode 已登录（订阅可用）的前提下，通过本地 server 的
`POST /api/experimental/generate/text` 取得文本回复。本模块实现
`ChatLLM` 协议（`complete(system, user, *, json_mode=False) -> str`）：

- **登录门槛**：`complete` 第一步是 `require_provider_login`
  （缺省 provider `opencode-go`）；未登录时抛 `ProviderLoginError`，
  绝不发起 HTTP 请求、也不启动子进程。`login_provider=None` 显式跳过
  （高级用法：调用方自担未登录风险）。
- **通道选择（有序）**：
  1. `base_url`（参数 > `LOOP_OPENCODE_SERVER_URL`）→ 标准库 `urllib`
     直连 `POST {base}/api/experimental/generate/text`（不跟随重定向）；
  2. 否则 CLI 兜底：`<opencode> api post /api/experimental/generate/text
     --data <json>`，借用 `opencode api` 的服务发现与认证；解析到批处理 /
     PowerShell 垫片（JSON 会经过命令解释器）时安全拒绝。
- **环境变量**：`LOOP_OPENCODE_SERVER_URL` / `LOOP_OPENCODE_MODEL`
  （`provider/model[#variant]`）/ `LOOP_OPENCODE_TIMEOUT`（秒，缺省 60）/
  `OPENCODE_BIN`（CLI 兜底命令前缀，解析语义复用 `provider_login`）。
- **错误模型**：连接失败 / 超时 / 5xx 等 → `LLMTransientError`；
  400 / 401 / 404 / 422 等其余 HTTP → `LLMPermanentError`（消息带
  「server 可能是旧版本」护栏提示）；响应不是 `{data:{text}}` →
  `LLMResponseError`。

安全边界：不读取、不导出、不打印凭据（不碰 `auth.json`）；错误信息里的
响应原文先经 `redact_secrets` 脱敏再限长。生成端点是无状态的：不封装
OpenCode 的 agent 语义，也不追 session 事件流。
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from ._process import run as run_process
from .llm import (
    MAX_RESPONSE_BYTES,
    LLMError,
    LLMPermanentError,
    LLMResponseError,
    LLMTransientError,
    classify_status,
)
from .provider_login import (
    LoginBackend,
    LoginBackendError,
    _opencode_command,
    require_provider_login,
)
from .redact import redact_secrets

#: server 生成端点的路径（无状态、一次性返回文本）。
GENERATE_PATH = "/api/experimental/generate/text"

#: 缺省登录检查的 provider（与 `opencode auth list` 的集成名归一化后一致）。
DEFAULT_LOGIN_PROVIDER = "opencode-go"

#: 环境变量：server 地址 / 模型 ref / 请求超时（秒）。
ENV_SERVER_URL = "LOOP_OPENCODE_SERVER_URL"
ENV_MODEL = "LOOP_OPENCODE_MODEL"
ENV_TIMEOUT = "LOOP_OPENCODE_TIMEOUT"

#: 请求超时缺省值（秒）。
DEFAULT_TIMEOUT_S = 60.0

#: 错误信息里响应摘要的最大长度：先脱敏，再截断（超出时追加省略号）。
ERROR_EXCERPT_LIMIT = 300

#: 写进 `LLMError.provider` 的 provider 名，便于下游分诊。
PROVIDER_NAME = "opencode-server"

#: json_mode 的提示后缀：生成端点没有 JSON 模式，只能靠提示词约束。
JSON_ONLY_SUFFIX = "\n\n只输出 JSON，不要 markdown 代码块或任何额外解释。"

#: 永久错误附带的版本护栏提示：端点 / 参数不匹配多半是 server 太旧。
VERSION_GUARD_HINT = "；server 可能是旧版本：请升级 OpenCode 后重试。"

#: 404 提示里模型 ref 的最大展示长度（模型名不是凭据，但仍限长）。
MODEL_HINT_LIMIT = 120

#: CLI 兜底的请求体上限（字符）：JSON 经 argv 传递，超长拒绝并提示走 HTTP 通道（G09）。
CLI_BODY_LIMIT = 64_000
#: 整条命令行的安全上限（M6）：Windows CreateProcess 约 32k，留余量给解释器与路径；
#: POSIX 的 ARG_MAX 大得多，由 CLI_BODY_LIMIT 主导。
MAX_COMMAND_LINE_CHARS = 30_000 if os.name == "nt" else 200_000

#: CLI 失败时按 stderr 特征粗分瞬时/永久（CLI 没有稳定的退出码契约，G09）。
_TRANSIENT_CLI_MARKERS = (
    "timeout",
    "timed out",
    "etimedout",
    "econnreset",
    "econnrefused",
    "econnaborted",
    "enotfound",
    "temporarily",
    "rate limit",
    "429",
)


def _env_fingerprint(env: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    """环境指纹（登录检查缓存的键）：环境变化即重新探测（M7）。"""
    return tuple(sorted((str(key), str(value)) for key, value in env.items()))


def _cli_error_is_transient(text: str) -> bool:
    """CLI 失败信息粗分瞬时/永久：网络类关键词或 HTTP 5xx（与 HTTP 通道同口径，M8）。"""
    lowered = (text or "").lower()
    if any(marker in lowered for marker in _TRANSIENT_CLI_MARKERS):
        return True
    # HTTP 通道把 500–599 归为瞬时：CLI 的 stderr 常带状态码，同样按 5xx 处理。
    return re.search(r"\b5\d{2}\b", lowered) is not None


def _validate_component(label: str, value: str, *, allow_slash: bool) -> None:
    """校验模型引用的一段：非空、无空路径段、无空白 / 控制字符 / `#`。

    `parse` 与直接构造走同一口径（`ModelRef.__post_init__`）；`allow_slash`
    只对模型 id 打开，以保留合法的嵌套 id（如 `meta-llama/llama-3`）。
    """
    if not value:
        raise ValueError(f"模型引用的 {label} 为空")
    if not allow_slash and "/" in value:
        raise ValueError(f"模型引用的 {label} 不能包含 `/`：{value!r}")
    for part in value.split("/"):
        if not part:
            raise ValueError(f"模型引用的 {label} 含空路径段：{value!r}")
        if any(ch.isspace() or not ch.isprintable() or ch == "#" for ch in part):
            raise ValueError(f"模型引用的 {label} 含空白 / 控制字符或 `#`：{value!r}")


@dataclass(frozen=True)
class ModelRef:
    """模型引用 `provider/id[#variant]`，可转成 server 的 `Model.Ref` 载荷。

    `id` 允许包含 `/`（只按首个 `/` 切分 provider），例如
    `openrouter/meta-llama/llama-3`；`#variant` 可选，给出时必须非空。
    解析与直接构造共用同一套校验：空段、空白 / 控制字符、`#` 一律拒绝。
    """

    provider_id: str
    model_id: str
    variant: str | None = None

    def __post_init__(self) -> None:
        """统一校验：`parse` 与直接构造同口径，非法对象在构造期就失败。"""
        _validate_component("provider", self.provider_id, allow_slash=False)
        _validate_component("model id", self.model_id, allow_slash=True)
        if self.variant is not None:
            _validate_component("variant", self.variant, allow_slash=False)

    @classmethod
    def parse(cls, text: str) -> ModelRef:
        """解析 `provider/id[#variant]`；格式 / 空段 / 重复 `#` 等非法输入抛 `ValueError`。"""
        body = (text or "").strip()
        if not body:
            raise ValueError("模型引用为空：期望 `provider/model[#variant]`")
        if body.count("#") > 1:
            raise ValueError(f"模型引用最多一个 `#variant` 分隔符：{text!r}")
        ref, marker, variant = body.partition("#")
        provider, sep, model = ref.partition("/")
        if not sep:
            raise ValueError(f"模型引用格式非法（期望 `provider/model[#variant]`）：{text!r}")
        return cls(provider_id=provider, model_id=model, variant=variant if marker else None)

    def to_payload(self) -> dict[str, str]:
        """转成 server 的 `Model.Ref`：`providerID` / `id` / 可选 `variant`。"""
        payload = {"providerID": self.provider_id, "id": self.model_id}
        if self.variant is not None:
            payload["variant"] = self.variant
        return payload


def _env_value(env: Mapping[str, str], key: str) -> str | None:
    """读环境变量：Windows 上键大小写不敏感（与 `provider_login` 语义一致）。"""
    if key in env:
        return env[key]
    if os.name == "nt":
        lowered = key.lower()
        for name, value in env.items():
            if name.lower() == lowered:
                return value
    return None


def _positive_timeout(default: float, raw: str | None) -> float:
    """解析超时：`raw` 合法且为正时优先，否则用 `default`；都不合法回缺省值。"""
    value: float = default
    if raw is not None:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            value = default
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_TIMEOUT_S
    return value


def _excerpt(text: str) -> str:
    """错误信息里的响应摘要：先脱敏，再限长。"""
    return redact_secrets(text.strip(), limit=ERROR_EXCERPT_LIMIT)


def _check_size(raw: bytes) -> bytes:
    """响应体上限守卫：HTTP 与注入 transport 共用，超限抛 `LLMResponseError`。"""
    if len(raw) > MAX_RESPONSE_BYTES:
        raise LLMResponseError(
            f"{PROVIDER_NAME}: 响应超过 {MAX_RESPONSE_BYTES} 字节上限", provider=PROVIDER_NAME
        )
    return raw


def _build_prompt(system: str, user: str, *, json_mode: bool) -> str:
    """拼 prompt：system + 空行 + user（framework 惯例）；json_mode 追加 JSON 约束。"""
    prompt = f"{system}\n\n{user}" if system else user
    if json_mode:
        prompt += JSON_ONLY_SUFFIX
    return prompt


def _decode_text(raw: bytes) -> str:
    """解析 `{data:{text}}`；非 JSON 或缺字段都抛 `LLMResponseError`（摘要有界脱敏）。"""
    text = raw.decode("utf-8", "replace") if raw else ""
    source = text[: ERROR_EXCERPT_LIMIT * 4]
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        shown = _excerpt(source) if text.strip() else "（空响应）"
        raise LLMResponseError(f"{PROVIDER_NAME}: 响应不是 JSON：{shown}", provider=PROVIDER_NAME) from None
    data = payload.get("data") if isinstance(payload, dict) else None
    value = data.get("text") if isinstance(data, dict) else None
    if not isinstance(value, str):
        raise LLMResponseError(
            f"{PROVIDER_NAME}: 响应缺少 data.text：{_excerpt(source)}", provider=PROVIDER_NAME
        )
    return value


def _status_error_class(status: int) -> type[LLMError]:
    """本通道的状态映射：5xx 一律瞬时，其余沿用 `llm.classify_status`。

    `llm.py` 只列举了部分 5xx（500/502/503/504）；订阅通道显式收全部
    500–599，同时不改其他 LLM 通道的重试策略。
    """
    if 500 <= status <= 599:
        return LLMTransientError
    return classify_status(status)


def _model_ref_text(model: ModelRef) -> str:
    """展示用模型 ref：`provider/id[#variant]`，限长到 `MODEL_HINT_LIMIT`。

    模型名不是凭据（且 `ModelRef` 已拒绝空白 / 控制字符），只截断、不脱敏；
    脱敏只作用于响应摘要。
    """
    text = f"{model.provider_id}/{model.model_id}"
    if model.variant is not None:
        text += f"#{model.variant}"
    if len(text) > MODEL_HINT_LIMIT:
        text = text[: MODEL_HINT_LIMIT - 1] + "…"
    return text


def _not_found_hint(model: ModelRef | None) -> str:
    """404 的可操作上下文：已配置模型（限长）+ 两条排查建议。

    只展示模型 ref 与命令建议；不含认证头、密码或原始响应全文。
    """
    source = f"已配置 model={_model_ref_text(model)}；" if model is not None else ""
    return (
        f"404 排查：{source}"
        "1) 核对 `opencode service status` 的 server 地址与 `opencode --version`"
        "（server 可能是旧版本：请升级 OpenCode 后重试）；"
        "2) 核对 server 的 `/api/model` 列表是否包含该模型"
        "（demo 可运行 `full_demo subscription models`）。"
    )


def _http_error(error: urllib.error.HTTPError, *, model: ModelRef | None = None) -> LLMError:
    """把 `HTTPError` 映射成设计的错误类，并附脱敏限长的响应摘要。

    读取窗口比展示上限宽 4 倍：先脱敏再截断，避免密钥在截断边界被切出前缀。
    404 额外给出模型 ref（限长）与排查建议：端点缺失和模型不存在都会 404。
    """
    status = error.code
    try:
        excerpt = error.read(ERROR_EXCERPT_LIMIT * 4).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - 摘要只是诊断，读失败不改变错误分类
        excerpt = ""
    finally:
        error.close()
    message = f"{PROVIDER_NAME}: HTTP {status}: {_excerpt(excerpt)}"
    error_cls = _status_error_class(status)
    if status == 404:
        message += "；" + _not_found_hint(model)
    elif error_cls is LLMPermanentError:
        message += VERSION_GUARD_HINT
    return error_cls(message, provider=PROVIDER_NAME, status=status)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁用自动重定向：3xx 直接作为 `HTTPError` 返回，绝不向新地址转发请求。"""

    # 标准库签名；返回 None = 不生成重定向请求，urllib 随后抛 HTTPError。
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


#: 会重新解释 argv 的命令解释器：生成通道拒绝把 JSON 交给它们。
_INTERPRETERS = frozenset({"cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe"})
#: 只在 Windows 上算解释器的名字（POSIX 上叫 `cmd` 的可能是普通程序）。
_WINDOWS_ONLY_INTERPRETERS = frozenset({"cmd", "cmd.exe"})


def _command_interpreter(command: Sequence[str]) -> str | None:
    """命令首段若是命令解释器（批处理 / PowerShell 垫片），返回其名字。"""
    if not command:
        return None
    name = os.path.basename(command[0]).lower()
    if name not in _INTERPRETERS:
        return None
    if name in _WINDOWS_ONLY_INTERPRETERS and os.name != "nt":
        return None
    return name


class OpenCodeServerLLM:
    """`ChatLLM` 实现：登录验证 → 本地 server 生成端点 → 文本。

    构造参数（缺省从 `env` 或 `os.environ` 读取）：

    - `base_url`：server 地址（如 `http://127.0.0.1:4096`）；显式参数优先于
      `LOOP_OPENCODE_SERVER_URL`。缺省为空 → 走 CLI 兜底。
    - `model`：`ModelRef` 或 `provider/model[#variant]` 字符串；缺省读
      `LOOP_OPENCODE_MODEL`，再缺省则不传 model 字段（用 server 默认模型）。
    - `timeout`：请求超时（秒）。保持缺省值 `60` 时允许 `LOOP_OPENCODE_TIMEOUT`
      覆盖；显式传入其他值时以参数为准。
    - `headers`：额外 HTTP 头（只在 HTTP 通道生效）。
    - `env`：读取环境变量的映射（缺省 `os.environ`；测试可注入）。
    - `login_provider`：登录检查的 provider（缺省 `opencode-go`；`None` 跳过检查）。
    - `backends`：登录来源后端（透传给 `require_provider_login`）。
    - `transport`：HTTP 传输注入 `(url, body) -> bytes`（测试用，不经过 urllib）。
    """

    name = PROVIDER_NAME

    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str | ModelRef | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
        headers: Mapping[str, str] | None = None,
        env: Mapping[str, str] | None = None,
        login_provider: str | None = DEFAULT_LOGIN_PROVIDER,
        backends: Sequence[LoginBackend] | None = None,
        transport: Callable[[str, bytes], bytes] | None = None,
    ) -> None:
        self._env: Mapping[str, str] = os.environ if env is None else env
        resolved_url = base_url if base_url else _env_value(self._env, ENV_SERVER_URL)
        self.base_url: str | None = resolved_url.rstrip("/") if resolved_url else None
        model_value = model if model is not None else _env_value(self._env, ENV_MODEL)
        self.model: ModelRef | None = None
        if model_value is not None and str(model_value).strip():
            self.model = model_value if isinstance(model_value, ModelRef) else ModelRef.parse(model_value)
        env_timeout = _env_value(self._env, ENV_TIMEOUT)
        self.timeout = _positive_timeout(
            timeout, env_timeout if timeout == DEFAULT_TIMEOUT_S else None
        )
        self._headers = dict(headers or {})
        self.login_provider = login_provider
        self._backends = None if backends is None else list(backends)
        self._transport = transport
        # 登录检查缓存以环境指纹为键：self._env 可能指向可变的 os.environ（M7）。
        self._login_fingerprint: tuple[tuple[str, str], ...] | None = None

    @property
    def endpoint(self) -> str | None:
        """HTTP 生成端点；`base_url` 缺省时为 None（此时走 CLI）。"""
        return None if self.base_url is None else f"{self.base_url}{GENERATE_PATH}"

    def complete(self, system: str, user: str, *, json_mode: bool = False) -> str:
        """生成一次文本：先验证登录，再按通道发请求，最后解析 `{data:{text}}`。"""
        self._require_login()
        payload: dict[str, object] = {"prompt": _build_prompt(system, user, json_mode=json_mode)}
        if self.model is not None:
            payload["model"] = self.model.to_payload()
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        raw = self._post_http(body) if self.base_url is not None else self._post_cli(body)
        return _decode_text(raw)

    def _require_login(self) -> None:
        """登录门槛：未登录抛 `ProviderLoginError`（在发请求 / 起子进程之前）。

        成功结果按**环境指纹**缓存（G09/M7）：同一环境不重复探测；`self._env` 指向
        `os.environ` 或调用方修改了 env 时，指纹变化即重新检查。失败不缓存。
        """
        if self.login_provider is None:
            return
        fingerprint = _env_fingerprint(self._env)
        if self._login_fingerprint == fingerprint:
            return
        require_provider_login(self.login_provider, self._env, backends=self._backends)
        self._login_fingerprint = fingerprint

    def _request_headers(self) -> dict[str, str]:
        """合并额外头：同名（大小写不敏感）覆盖缺省值，避免发出重复头。"""
        merged: dict[str, str] = {"Content-Type": "application/json"}
        for name, value in self._headers.items():
            for existing in [key for key in merged if key.lower() == name.lower()]:
                del merged[existing]
            merged[name] = value
        return merged

    def _post_http(self, body: bytes) -> bytes:
        """HTTP 通道：注入的 transport 优先，否则 urllib；错误按设计表分类。

        - 禁用自动重定向（`_NoRedirect`）：3xx 作为受控错误，绝不换地址重放；
        - 请求构造也在保护范围内：非法 URL / 请求头稳定映射为永久错误；
        - 所有外部异常先脱敏再限长，并以 `from None` 切断原始异常链。
        """
        url = self.endpoint
        assert url is not None  # 只在 base_url 非空时调用
        if self._transport is not None:
            try:
                raw = self._transport(url, body)
            except urllib.error.HTTPError as exc:
                raise _http_error(exc, model=self.model) from None
            except LLMError:
                raise
            except (OSError, http.client.HTTPException) as exc:
                # URLError / 超时 / 连接重置都是 OSError 子类。
                reason = getattr(exc, "reason", exc)
                raise LLMTransientError(
                    f"{PROVIDER_NAME}: 请求失败：{_excerpt(str(reason))}", provider=PROVIDER_NAME
                ) from None
            return _check_size(raw)
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            request = urllib.request.Request(
                url, data=body, headers=self._request_headers(), method="POST"
            )
            with opener.open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise _http_error(exc, model=self.model) from None
        except http.client.InvalidURL as exc:
            raise LLMPermanentError(
                f"{PROVIDER_NAME}: 非法 URL：{_excerpt(str(exc))}", provider=PROVIDER_NAME
            ) from None
        except ValueError as exc:
            raise LLMPermanentError(
                f"{PROVIDER_NAME}: 请求配置非法：{_excerpt(str(exc))}", provider=PROVIDER_NAME
            ) from None
        except (OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            raise LLMTransientError(
                f"{PROVIDER_NAME}: 请求失败：{_excerpt(str(reason))}", provider=PROVIDER_NAME
            ) from None
        return _check_size(raw)

    def _post_cli(self, body: bytes) -> bytes:
        """CLI 兜底：`opencode api post <path> --data <json>`，复用其服务发现与认证。

        JSON 绝不经过命令解释器：解析到批处理 / PowerShell 垫片时在启动前拒绝。
        请求体经 argv 传递（CLI 只提供 `--data`）：超过 `CLI_BODY_LIMIT` 直接拒绝并
        提示改用 HTTP 通道（G09）。子进程走共享的受控执行器（总截止时间、有界输出、
        进程树清理，S01/G08）；非零退出按 stderr 特征区分瞬时与永久（G09）。
        """
        try:
            command = _opencode_command(self._env)
        except LoginBackendError as exc:
            raise LLMPermanentError(f"{PROVIDER_NAME}: {exc}", provider=PROVIDER_NAME) from None
        interpreter = _command_interpreter(command)
        if interpreter is not None:
            raise LLMPermanentError(
                f"{PROVIDER_NAME}: 拒绝经命令解释器（{interpreter}）传递 JSON："
                "请改用 HTTP 通道（LOOP_OPENCODE_SERVER_URL），或把 OPENCODE_BIN 指向原生 .exe。",
                provider=PROVIDER_NAME,
            )
        text = body.decode("utf-8")
        if len(text) > CLI_BODY_LIMIT:
            raise LLMPermanentError(
                f"{PROVIDER_NAME}: 请求体 {len(text)} 字符超过 CLI 通道上限 {CLI_BODY_LIMIT}："
                "请缩短输入或改用 HTTP 通道（LOOP_OPENCODE_SERVER_URL）。",
                provider=PROVIDER_NAME,
            )
        command += ["api", "post", GENERATE_PATH, "--data", text]
        # 静态 body 上限只是粗筛：整条命令行（含可执行文件与参数）也要守住平台上限（M6）。
        line_length = len(subprocess.list2cmdline([str(part) for part in command]))
        if line_length > MAX_COMMAND_LINE_CHARS:
            raise LLMPermanentError(
                f"{PROVIDER_NAME}: 命令行 {line_length} 字符超过本平台安全上限 "
                f"{MAX_COMMAND_LINE_CHARS}：请缩短输入或改用 HTTP 通道（LOOP_OPENCODE_SERVER_URL）。",
                provider=PROVIDER_NAME,
            )
        try:
            result = run_process(
                command,
                # G10：env 是覆盖项，子进程环境 = os.environ ⊕ env。
                env={**os.environ, **self._env},
                timeout=self.timeout,
                max_output=MAX_RESPONSE_BYTES,
                merge_stderr=False,
            )
        except OSError as exc:
            raise LLMPermanentError(
                f"{PROVIDER_NAME}: 无法启动 OpenCode CLI：{_excerpt(str(exc))}",
                provider=PROVIDER_NAME,
            ) from None
        if result.timed_out:
            # 清理未确认成功必须进入受控错误说明（共享件只负责报告事实）。
            note = "" if result.cleanup_ok else "（进程树清理未确认成功，可能有残留进程）"
            raise LLMTransientError(
                f"{PROVIDER_NAME}: `opencode api` 超时（{self.timeout:g}s）{note}",
                provider=PROVIDER_NAME,
            )
        if result.returncode != 0:
            stderr_text = result.stderr or result.output
            # CLI 没有稳定的退出码契约：按 stderr 的网络类特征粗分，其余按永久错误（G09）。
            transient = _cli_error_is_transient(stderr_text)
            error = LLMTransientError if transient else LLMPermanentError
            raise error(
                f"{PROVIDER_NAME}: `opencode api post` 失败（退出码 {result.returncode}）："
                f"{_excerpt(stderr_text)}",
                provider=PROVIDER_NAME,
            )
        return result.output.encode("utf-8")
