"""provider 登录验证：只解析 `opencode auth list` 的表格，全程不读取凭据。

下游在调用 LLM provider 之前用它判断「该 provider 是否已登录 / 订阅可用」：

- `list_integrations`：聚合所有可见集成（Integration / Label / Source 三列）；
- `provider_login_status`：按归一化名精确匹配，返回可序列化状态；
- `require_provider_login`：未登录时抛 `ProviderLoginError`（含可操作指引）。

安全边界：不读 `auth.json`、数据库或环境变量里的 key，只跑 CLI 并解析三列
表格。CLI 缺失 / 超时 / 非零退出不抛异常，而是降级为 `logged_in=False` +
可操作说明；stderr 一律经 `redact_secrets` 脱敏并限长（≤ 200 字符），
stdout 原文永不进入错误信息。

多 provider 通过 `LoginBackend` 协议扩展：内置 `OpenCodeAuthBackend`
（`name="opencode"`，读 `opencode auth list`）；下游可 `register_backend()`
全局注册，或单次调用传 `backends=[...]` 覆盖。后端探测失败抛
`LoginBackendError`（消息必须是对调用方安全的受控说明）；`OSError` /
`TimeoutExpired` 同样被降级，不阻塞后续后端。provider 名的归一化是唯一
匹配规则（"OpenCode Go" ↔ `opencode-go` ↔ `OpenCode_Go`），精确匹配、不是前缀。

CLI 调用：`OPENCODE_BIN`（默认 `opencode`）可含参数，按调用方 `env` 的
`PATH` / `PATHEXT` 解析；Windows 上 `.cmd/.bat` 经 `COMSPEC`、`.ps1` 经
PowerShell。输出捕获到临时文件而不是管道：孙进程会继承管道写端，直接子
进程退出后读取仍等不到 EOF（Windows 上会永久挂住）；文件没有这个概念，
直接子进程退出即可读回。超时（`LOOP_PROVIDER_LOGIN_TIMEOUT`，默认 10 秒）
会终止整棵进程树，并在有界宽限期内回收，不遗留运行中的 CLI，也不会无限
阻塞。
"""

from __future__ import annotations

import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Protocol

from .errors import ExternalServiceFailure
from .observability import span
from .redact import redact_secrets

#: 只有这两种来源算「已登录」（其余来源列出但不算）。
AVAILABLE_SOURCES = frozenset({"stored", "environment"})

#: 指定 opencode 命令前缀的环境变量（可含参数，如 `python fake.py`）。
OPENCODE_BIN_ENV = "OPENCODE_BIN"
#: CLI 超时（秒）的环境变量。
TIMEOUT_ENV = "LOOP_PROVIDER_LOGIN_TIMEOUT"
#: CLI 默认超时（秒）。
DEFAULT_TIMEOUT_S = 10.0
#: 错误信息里 stderr 摘要的最大长度：先脱敏，再截断（省略号计入）。
STDERR_LIMIT = 200

#: 超时上限：更大的有限值会被钳制，避免平台等待接口溢出。
_MAX_TIMEOUT_S = 1_000_000.0
#: 超时清理：每一步（taskkill / 回收管道 / wait）的宽限期（秒）。
_REAP_GRACE_S = 2.0
#: 调用方 env 未提供 PATHEXT 时的 Windows 默认扩展名。
_DEFAULT_PATHEXT = (".COM", ".EXE", ".BAT", ".CMD")
#: 显式可执行后缀：命中时不再追加 PATHEXT 里的其他扩展名。
_EXPLICIT_SUFFIXES = frozenset({".exe", ".com", ".bat", ".cmd", ".ps1"})

#: 表格列分隔：2 个以上空白（Integration 名可含单个空格，不能用 split）。
_COLUMN_SPLIT_RE = re.compile(r"\s{2,}")
#: provider 名归一化：空白 / 下划线 / 点折叠为 '-'。
_NAME_SPLIT_RE = re.compile(r"[\s_.]+")
#: 连续 '-' 合并。
_DASH_RUN_RE = re.compile(r"-{2,}")
#: 同一 provider 多行时的来源优先级：stored → environment → 其余。
_SOURCE_PRIORITY = {"stored": 0, "environment": 1}


def normalize_provider(name: str) -> str:
    """归一化 provider 名：strip → lower → `[\\s_.]+` 折叠为 '-' → 合并连续 '-'。"""
    collapsed = _NAME_SPLIT_RE.sub("-", name.strip().lower())
    return _DASH_RUN_RE.sub("-", collapsed)


@dataclass(frozen=True)
class Integration:
    """一个已配置的 provider 集成（来自某个后端表格的一行）。"""

    integration: str
    label: str
    source: str
    backend: str

    @property
    def normalized(self) -> str:
        """归一化后的集成名（与查询名精确匹配）。"""
        return normalize_provider(self.integration)

    def to_dict(self) -> dict[str, object]:
        """可序列化视图（字段与 dataclass 一致）。"""
        return {
            "integration": self.integration,
            "label": self.label,
            "source": self.source,
            "backend": self.backend,
        }


@dataclass(frozen=True)
class ProviderLoginStatus:
    """单个 provider 的登录状态；CLI 失败时 `logged_in=False` 且 `error` 非空。"""

    provider: str
    logged_in: bool
    source: str | None = None
    integration: str | None = None
    label: str | None = None
    backend: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, object]:
        """可序列化视图（字段与 dataclass 一致）。"""
        return {
            "provider": self.provider,
            "logged_in": self.logged_in,
            "source": self.source,
            "integration": self.integration,
            "label": self.label,
            "backend": self.backend,
            "error": self.error,
        }


class ProviderLoginError(RuntimeError, ExternalServiceFailure):
    """provider 未登录；消息含可操作指引，不含原始 CLI 输出。"""


class LoginBackendError(RuntimeError, ExternalServiceFailure):
    """后端探测失败（可由核心降级）。

    消息必须是对调用方安全、可直接展示的受控说明：不得包含原始 CLI
    输出、凭据或未脱敏的外部内容。
    """


class LoginBackend(Protocol):
    """登录来源后端：一个名字 + 一次探测。

    探测失败可以抛 `LoginBackendError`（受控消息）；核心也会降级
    `OSError` 与 `TimeoutExpired`，不阻塞后续后端。
    """

    name: str

    def list_integrations(self, env: Mapping[str, str]) -> list[Integration]:
        """读取该后端可见的集成列表。"""
        ...


class OpenCodeAuthBackend:
    """内置后端：跑 `opencode auth list` 并解析三列表格。"""

    name = "opencode"

    def list_integrations(self, env: Mapping[str, str]) -> list[Integration]:
        # 子命令必须显式追加：裸 `opencode` 会启动交互式 TUI，永远等不到退出。
        command = [*_opencode_command(env), "auth", "list"]
        output = _run_auth_list(command, env)
        return _parse_auth_list(output, backend=self.name)


#: 全局注册的额外后端（按注册顺序聚合，内置后端始终在最前）。
_REGISTERED_BACKENDS: list[LoginBackend] = []


def register_backend(backend: LoginBackend) -> None:
    """全局注册一个后端（本进程内生效，按注册顺序参与聚合）。"""
    _REGISTERED_BACKENDS.append(backend)


def default_backends() -> list[LoginBackend]:
    """默认后端顺序：内置 OpenCode 后端 + 全局注册的额外后端。"""
    return [OpenCodeAuthBackend(), *_REGISTERED_BACKENDS]


def _resolve_env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def _env_get(env: Mapping[str, str], key: str, default: str | None = None) -> str | None:
    """读环境变量：Windows 上键大小写不敏感（精确命中优先，再忽略大小写）。"""
    if key in env:
        return env[key]
    if os.name == "nt":
        lowered = key.lower()
        for name, value in env.items():
            if name.lower() == lowered:
                return value
    return default


def _collect(
    env: Mapping[str, str], backends: Sequence[LoginBackend] | None
) -> tuple[list[list[Integration]], list[str]]:
    """按后端顺序收集结果；失败的后端被跳过并留下受控说明。

    返回 (每个后端一组集成, 失败说明)。保留分组是为了让「后端先到者优先」
    不被来源优先级打乱。
    """
    groups: list[list[Integration]] = []
    errors: list[str] = []
    for backend in default_backends() if backends is None else backends:
        try:
            groups.append(list(backend.list_integrations(env)))
        except LoginBackendError as failure:
            errors.append(str(failure))
        except subprocess.TimeoutExpired:
            errors.append(f"后端 {backend.name} 探测超时，已降级。")
        except OSError:
            errors.append(f"后端 {backend.name} 探测失败（OSError），已降级。")
    return groups, errors


def list_integrations(
    env: Mapping[str, str] | None = None, *, backends: Sequence[LoginBackend] | None = None
) -> list[Integration]:
    """聚合所有后端的集成；失败的后端静默跳过（返回其余结果，可为空）。"""
    groups, _ = _collect(_resolve_env(env), backends)
    return [item for group in groups for item in group]


def _select(groups: Sequence[Sequence[Integration]], normalized: str) -> Integration | None:
    """先按后端顺序取首个含精确匹配项的后端，再在该后端内按来源优先级。"""
    for group in groups:
        matches = [item for item in group if item.normalized == normalized]
        if matches:
            return min(matches, key=lambda item: _SOURCE_PRIORITY.get(item.source, 2))
    return None


def provider_login_status(
    provider: str, env: Mapping[str, str] | None = None, *, backends: Sequence[LoginBackend] | None = None
) -> ProviderLoginStatus:
    """查询单个 provider 的登录状态；CLI 失败降级为 `error` 说明，不抛异常。"""
    normalized = normalize_provider(provider)
    groups, errors = _collect(_resolve_env(env), backends)
    match = _select(groups, normalized)
    if match is None:
        return ProviderLoginStatus(provider=normalized, logged_in=False, error=errors[0] if errors else None)
    return ProviderLoginStatus(
        provider=normalized,
        logged_in=match.source in AVAILABLE_SOURCES,
        source=match.source,
        integration=match.integration,
        label=match.label,
        backend=match.backend,
    )


def require_provider_login(
    provider: str, env: Mapping[str, str] | None = None, *, backends: Sequence[LoginBackend] | None = None
) -> ProviderLoginStatus:
    """已登录时返回状态；否则抛 `ProviderLoginError`（指引含 `opencode auth login`）。"""
    status = provider_login_status(provider, env, backends=backends)
    if status.logged_in:
        return status
    reasons: list[str] = []
    if status.source is not None and status.source not in AVAILABLE_SOURCES:
        # source 来自未验证的 CLI 输出：只给受控说明，不回显原值。
        reasons.append("当前凭据来源不算已登录（只认 stored / environment）")
    if status.error:
        reasons.append(status.error)
    detail = f"（{'；'.join(reasons)}）" if reasons else ""
    raise ProviderLoginError(f"provider {status.provider!r} 未登录{detail}：请先运行 `opencode auth login` 完成登录。")


def _split_command(prefix: str) -> list[str]:
    """按平台拆命令前缀；Windows 非 posix 模式保留引号，这里去掉成对引号。"""
    try:
        tokens = shlex.split(prefix, posix=os.name != "nt")
    except ValueError:
        raise LoginBackendError(
            f"{OPENCODE_BIN_ENV} 不是合法的命令前缀（引号未闭合？）：请修正后重试。"
        ) from None
    cleaned: list[str] = []
    for token in tokens:
        if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
            token = token[1:-1]
        cleaned.append(token)
    return cleaned


def _windows_extensions(env: Mapping[str, str]) -> list[str]:
    """调用方 PATHEXT（缺省默认值），并确保包含 .PS1（我们支持执行 .ps1）。"""
    raw = _env_get(env, "PATHEXT") or ""
    pathext = [ext for ext in raw.split(os.pathsep) if ext] or list(_DEFAULT_PATHEXT)
    if ".PS1" not in [ext.upper() for ext in pathext]:
        pathext.append(".PS1")
    return pathext


def _first_executable(directories: Sequence[str], candidates: Sequence[str]) -> str | None:
    """在给定目录里找第一个存在的候选可执行文件。"""
    for directory in directories:
        for candidate in candidates:
            full = os.path.join(directory, candidate)
            if os.path.isfile(full) and os.access(full, os.F_OK | os.X_OK):
                return full
    return None


def _resolve_executable(command: str, env: Mapping[str, str]) -> str | None:
    """按调用方提供的 PATH / PATHEXT 解析可执行文件，不读宿主环境。"""
    if os.name != "nt":
        if os.path.dirname(command):
            # 显式路径：与 PATH 无关。
            if os.path.isfile(command) and os.access(command, os.F_OK | os.X_OK):
                return command
            return None
        path = _env_get(env, "PATH")
        return None if path is None else shutil.which(command, path=path)
    if not command:
        return None
    pathext = _windows_extensions(env)
    known = {ext.lower() for ext in pathext} | _EXPLICIT_SUFFIXES
    if os.path.splitext(command)[1].lower() in known:
        candidates = [command]
    else:
        candidates = [command + ext for ext in pathext]
    if os.path.dirname(command):
        # 显式路径：直接判定，与 PATH 无关。
        return _first_executable([""], candidates)
    path = _env_get(env, "PATH")
    if path is None:
        # 缺 PATH 时绝不隐式回退宿主 PATH，否则可能执行到别的 CLI。
        return None
    return _first_executable(path.split(os.pathsep), candidates)


def _powershell(env: Mapping[str, str]) -> str | None:
    """解析 PowerShell：先查调用方 PATH，再从 SystemRoot 推导。"""
    found = _resolve_executable("powershell", env)
    if found is not None:
        return found
    system_root = _env_get(env, "SystemRoot")
    if system_root:
        derived = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if derived.is_file():
            return str(derived)
    return None


def _opencode_command(env: Mapping[str, str]) -> list[str]:
    """解析 `OPENCODE_BIN` 为可执行命令；Windows 垫片按后缀包装。"""
    prefix = _env_get(env, OPENCODE_BIN_ENV)
    tokens = _split_command("opencode" if prefix is None else prefix)
    if not tokens or not tokens[0]:
        raise LoginBackendError(f"{OPENCODE_BIN_ENV} 为空：请设置为 opencode 可执行文件或命令前缀。")
    executable = _resolve_executable(tokens[0], env)
    if executable is None:
        raise LoginBackendError(f"找不到 {OPENCODE_BIN_ENV} 指定的可执行文件：请安装 OpenCode，或把它指向正确的命令。")
    args = tokens[1:]
    suffix = Path(executable).suffix.lower()
    if suffix in {".cmd", ".bat"}:
        comspec = _env_get(env, "COMSPEC") or "cmd.exe"
        return [comspec, "/d", "/c", executable, *args]
    if suffix == ".ps1":
        shell = _powershell(env)
        if shell is None:
            raise LoginBackendError(
                f"找不到 PowerShell 来执行 .ps1：请安装 PowerShell，或把 {OPENCODE_BIN_ENV} 指向 .exe/.cmd。"
            )
        return [shell, "-NoProfile", "-NonInteractive", "-File", executable, *args]
    return [executable, *args]


def _timeout_seconds(env: Mapping[str, str]) -> float:
    """读取超时配置；缺省 / 非法 / 非有限 / 非正数时回退默认，过大会被钳制。"""
    raw = _env_get(env, TIMEOUT_ENV)
    if raw is None:
        return DEFAULT_TIMEOUT_S
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_TIMEOUT_S
    return min(value, _MAX_TIMEOUT_S)


def _stderr_excerpt(stderr: str) -> str:
    """stderr 摘要：先脱敏，再截断到 `STDERR_LIMIT` 以内（省略号计入）。"""
    text = redact_secrets(stderr.strip())
    if len(text) > STDERR_LIMIT:
        text = text[: STDERR_LIMIT - 1] + "…"
    return text


def _drain(process: subprocess.Popen[str]) -> None:
    """daemon 线程里把管道读干净；可能一直阻塞，但不会拖住公共 API。"""
    try:
        process.communicate()
    except Exception:  # noqa: BLE001, S110 - 清理线程只负责收敛，不允许再抛出；异常无需记录
        pass


def _reap_bounded(process: subprocess.Popen[str]) -> None:
    """有界回收管道：先限时 communicate，再把阻塞收敛交给 daemon 线程。"""
    try:
        process.communicate(timeout=_REAP_GRACE_S)
        return
    except subprocess.TimeoutExpired:
        pass
    drain = threading.Thread(target=_drain, args=(process,), daemon=True)
    drain.start()
    drain.join(_REAP_GRACE_S)
    try:
        process.wait(timeout=_REAP_GRACE_S)
    except subprocess.TimeoutExpired:
        pass


def _terminate_tree(process: subprocess.Popen[Any]) -> None:
    """超时清理：终止整棵进程树，并有界回收管道。

    Windows 上直接 `kill()` 只杀 `cmd.exe`；孙进程（如 node）仍持有
    stdout/stderr 管道时，后续 `communicate()` 会永久阻塞，所以先 `taskkill /T`。
    POSIX 上用独立会话 + `killpg` 达到同样效果。taskkill 本身带超时：
    它卡住或失败时，后面的回收也必须按时返回。
    """
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                timeout=_REAP_GRACE_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    try:
        process.kill()
    except OSError:
        pass
    _reap_bounded(process)


def _read_capture(stream: IO[str]) -> str:
    """读回捕获文件：从头开始，读当前已落盘的内容。"""
    stream.seek(0)
    return stream.read()


def _run_auth_list(command: Sequence[str], env: Mapping[str, str]) -> str:
    """跑一次 auth list；失败抛 `LoginBackendError`（受控说明），成功返回 stdout。

    stdout/stderr 捕获到临时文件而不是管道：孙进程会继承管道写端，直接子进程
    退出后读取等不到 EOF（Windows 上会永久挂住）；文件没有这个概念，直接子进程
    退出即可读回。超时仍走 `_terminate_tree`（有界进程树清理）。
    """
    timeout = _timeout_seconds(env)
    # 只记超时这类安全元数据；CLI 输出与命令路径不进观测字段。
    with span("provider_login.auth_list", timeout_s=timeout):
        # POSIX：独立会话，超时可整组 kill（Windows 上该参数无效果）。
        start_new_session = os.name != "nt"
        with (
            tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as out_file,
            tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as err_file,
        ):
            process = subprocess.Popen(
                command,
                stdout=out_file,
                stderr=err_file,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                start_new_session=start_new_session,
            )
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _terminate_tree(process)
                raise LoginBackendError(
                    f"`opencode auth list` 超时（{timeout:g}s）：CLI 无响应，可调大 {TIMEOUT_ENV}。"
                ) from None
            stdout = _read_capture(out_file)
            stderr = _read_capture(err_file)
        if process.returncode != 0:
            excerpt = _stderr_excerpt(stderr)
            detail = f"：{excerpt}" if excerpt else ""
            raise LoginBackendError(
                f"`opencode auth list` 失败（退出码 {process.returncode}）{detail}；"
                "请运行 `opencode auth login` 或检查安装。"
            )
        return stdout


def _parse_auth_list(output: str, *, backend: str) -> list[Integration]:
    """逐行解析三列表格：首段 integration、末段 source、中间 join 成 label。"""
    integrations: list[Integration] = []
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        columns = _COLUMN_SPLIT_RE.split(stripped)
        if len(columns) < 3:
            continue
        if columns[0].strip().lower() in {"integration", "integrations"}:
            continue
        integrations.append(
            Integration(
                integration=columns[0],
                label=" ".join(columns[1:-1]),
                source=columns[-1],
                backend=backend,
            )
        )
    return integrations
