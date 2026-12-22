"""可观测性钩子：结构化日志 / 指标 / tracing 的最小协议与进程级注入点。

零硬依赖：命名与签名沿用 OpenTelemetry 的习惯（span / set_attribute /
record_error），但本模块不 import 任何 otel 包；下游要实现自己的适配器
（span 映射到 OTel tracer，count / observe 映射到 Prometheus 计数器 / 直方图，
log 映射到 stdlib logging 或 JSON 日志）。

- `Span`：一次 span 的句柄（`set_attribute` / `record_error`）；
- `Observability`：可注入的观测实现（`log` / `count` / `observe` / `span`）；
- `NoopObservability`：缺省实现，所有方法无操作（零副作用，单例复用）；
- `get_observability` / `set_observability`：读 / 换当前实现（进程级）；
  `set_observability(None)` 恢复 no-op，返回旧值便于恢复；
- `span(...)`：便捷入口，在当前实现上开 span，自动记录耗时，并把传播出去的
  异常交给 `record_error`；观测钩子自身失败绝不影响被观测流程；
- `safe_log` / `safe_count` / `safe_observe`：业务路径上调用钩子的守卫入口，
  注入实现抛异常时静默吞掉。

安全边界：埋点只放安全元数据（引擎名、节点数、步数、时长、provider 名、
decision 等），不记录凭据、prompt 原文、文件内容或路径。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from types import TracebackType
from typing import Any, Protocol

from .redact import redact_secrets

#: 交给适配器的异常摘要上限（字符）：原始异常可能带完整 prompt / 文件正文（S02）。
ERROR_DETAIL_LIMIT = 200


def _safe_exception(exc: BaseException) -> BaseException:
    """给观测适配器的安全异常视图：只有类型名与脱敏限长的摘要。

    原始异常可能携带完整 prompt、文件正文或凭据（S02 的「禁止记录」档），
    不能原样交给下游适配器落盘。适配器能拿到的是异常类型名与短摘要，
    定位靠 span 属性与日志里的结构化字段。
    """
    summary = redact_secrets(str(exc), limit=ERROR_DETAIL_LIMIT)
    return RuntimeError(f"{type(exc).__name__}: {summary}")


class Span(Protocol):
    """一次 tracing span 的句柄（OTel 习惯的子集）。"""

    def set_attribute(self, key: str, value: Any) -> None: ...

    def record_error(self, exc: BaseException) -> None: ...


class Observability(Protocol):
    """可注入的观测实现：日志 / 计数 / 直方图 / span（同步、尽力而为）。"""

    def log(self, level: str, message: str, **fields: Any) -> None: ...

    def count(self, name: str, value: int = 1, **tags: Any) -> None: ...

    def observe(self, name: str, value: float, **tags: Any) -> None: ...

    def span(self, name: str, **attributes: Any) -> AbstractContextManager[Span]: ...


class _NoopSpan:
    """no-op span 句柄：所有方法无操作。"""

    __slots__ = ()

    def set_attribute(self, key: str, value: Any) -> None:
        pass

    def record_error(self, exc: BaseException) -> None:
        pass


class _NoopSpanContext:
    """无状态的 no-op 上下文：单例复用，可嵌套、可并发。"""

    __slots__ = ()

    def __enter__(self) -> Span:
        return _NOOP_SPAN

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None


_NOOP_SPAN = _NoopSpan()
_NOOP_SPAN_CONTEXT = _NoopSpanContext()


class NoopObservability:
    """缺省实现：什么都不做（零副作用）。"""

    __slots__ = ()

    def log(self, level: str, message: str, **fields: Any) -> None:
        pass

    def count(self, name: str, value: int = 1, **tags: Any) -> None:
        pass

    def observe(self, name: str, value: float, **tags: Any) -> None:
        pass

    def span(self, name: str, **attributes: Any) -> AbstractContextManager[Span]:
        return _NOOP_SPAN_CONTEXT


_NOOP = NoopObservability()
_current: Observability = _NOOP


def get_observability() -> Observability:
    """当前观测实现（缺省 no-op）。"""
    return _current


def set_observability(obs: Observability | None) -> Observability:
    """替换当前实现并返回旧值；`obs=None` 恢复 no-op（进程级，非线程局部）。"""
    global _current
    previous = _current
    _current = _NOOP if obs is None else obs
    return previous


def _guard(call: Callable[..., object], *args: Any, **kwargs: Any) -> None:
    """尽力调用钩子：钩子自身异常一律吞掉（可观测性不改变业务行为）。"""
    try:
        call(*args, **kwargs)
    except Exception:  # noqa: BLE001, S110 - 钩子失败不得影响被观测流程，也无需记录
        pass


def safe_log(level: str, message: str, **fields: Any) -> None:
    """结构化日志的守卫入口：注入实现抛异常时静默吞掉。"""
    observability = get_observability()
    if observability is _NOOP:
        return
    _guard(observability.log, level, message, **fields)


def safe_count(name: str, value: int = 1, **tags: Any) -> None:
    """计数器的守卫入口：注入实现抛异常时静默吞掉。"""
    observability = get_observability()
    if observability is _NOOP:
        return
    _guard(observability.count, name, value, **tags)


def safe_observe(name: str, value: float, **tags: Any) -> None:
    """直方图的守卫入口：注入实现抛异常时静默吞掉。"""
    observability = get_observability()
    if observability is _NOOP:
        return
    _guard(observability.observe, name, value, **tags)


class _GuardedSpan:
    """span 句柄的守卫包装：`set_attribute` / `record_error` 失败一律吞掉。"""

    __slots__ = ("_handle",)

    def __init__(self, handle: Span) -> None:
        self._handle = handle

    def set_attribute(self, key: str, value: Any) -> None:
        _guard(self._handle.set_attribute, key, value)

    def record_error(self, exc: BaseException) -> None:
        _guard(self._handle.record_error, exc)


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[Span]:
    """在当前实现上开 span：自动记录耗时，异常时 record_error 并原样上抛。

    no-op 实现走短路（不建计时器）；钩子失败时退化为 no-op span，产出的句柄
    也是守卫包装（句柄方法失败同样不影响业务）。
    """
    observability = get_observability()
    if observability is _NOOP:
        yield _NOOP_SPAN
        return
    manager: AbstractContextManager[Span] | None
    try:
        manager = observability.span(name, **attributes)
    except Exception:  # noqa: BLE001 - 钩子失败退化为 no-op span，不改变业务
        manager = None
    if manager is None:
        yield _NOOP_SPAN
        return
    started = time.perf_counter()
    try:
        handle = manager.__enter__()
    except Exception:  # noqa: BLE001 - 钩子失败退化为 no-op span，不改变业务
        yield _NOOP_SPAN
        return
    caught: BaseException | None = None
    try:
        yield _GuardedSpan(handle)
    except GeneratorExit:
        raise
    except BaseException as exc:
        caught = exc
        # 适配器只拿安全视图：原始异常可能带完整 prompt / 文件正文（S02）。
        _guard(handle.record_error, _safe_exception(exc))
        raise
    finally:
        _guard(
            handle.set_attribute,
            "duration_ms",
            round((time.perf_counter() - started) * 1000.0, 3),
        )
        if caught is None:
            _guard(manager.__exit__, None, None, None)
        else:
            _guard(manager.__exit__, type(caught), caught, caught.__traceback__)


__all__ = [
    "NoopObservability",
    "Observability",
    "Span",
    "get_observability",
    "safe_count",
    "safe_log",
    "safe_observe",
    "set_observability",
    "span",
]
