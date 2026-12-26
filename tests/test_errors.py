"""异常层级（#36）：现有异常都挂到 `LoopGraphError` + 分类标记，旧捕获语义不变。"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from loop_graph_core.artifacts import ArtifactPathError
from loop_graph_core.config import ConfigError
from loop_graph_core.context import PathEscapeError
from loop_graph_core.debug.cdp import CDPError
from loop_graph_core.debug.dap import DAPError
from loop_graph_core.decision import DecisionError
from loop_graph_core.errors import (
    ConfigFailure,
    ExecutionFailure,
    ExternalServiceFailure,
    LoopGraphError,
    ProtocolFailure,
    StorageFailure,
)
from loop_graph_core.graph.dag import DagError, DagRoutingError
from loop_graph_core.graph.minigraph_engine import RecursionLimitError
from loop_graph_core.graph.spec import GraphSpecError
from loop_graph_core.graph.state import StateValidationError
from loop_graph_core.llm import (
    LLMConfigError,
    LLMError,
    LLMPermanentError,
    LLMResponseError,
    LLMTransientError,
    NodeOutputError,
    ProviderNotImplementedError,
)
from loop_graph_core.monitor import SamplingError
from loop_graph_core.plugins.errors import (
    PluginApiVersionError,
    PluginDisabledError,
    PluginError,
    PluginIntegrityError,
    PluginNotFoundError,
    PluginPathError,
    PluginReloadError,
    PluginSupersededError,
    PluginValidationError,
)
from loop_graph_core.provider_login import LoginBackendError, ProviderLoginError
from loop_graph_core.session import (
    RecoverRefusedError,
    SessionError,
    ThreadNotFoundError,
    ThreadStateError,
)
from loop_graph_core.store import (
    ArtifactCommitError,
    LockTimeoutError,
    StateTooLargeError,
    StoreError,
    TenantIdError,
    ThreadConflictError,
    ThreadIdError,
    UnsafePathError,
)
from loop_graph_core.tool_loop import ToolLoopError, ToolLoopLimitError, UnknownToolError
from loop_graph_core.toolkit.apply import PatchApplyError

#: 层级自身的根与分类标记（不是具体错误）。
ROOTS = frozenset(
    {LoopGraphError, ConfigFailure, ExecutionFailure, ProtocolFailure, StorageFailure, ExternalServiceFailure}
)

#: (异常类, 原第一基类, 分类标记)：原基类与分类都必须继续可捕获。
CASES: tuple[tuple[type[BaseException], type[BaseException], type[BaseException]], ...] = (
    # --- ConfigFailure：配置 / 声明 / 规格 / 调用参数 ---
    (ConfigError, ValueError, ConfigFailure),
    (GraphSpecError, ValueError, ConfigFailure),
    (DagError, GraphSpecError, ConfigFailure),
    (DagRoutingError, DagError, ConfigFailure),
    (LLMConfigError, ValueError, ConfigFailure),
    (ProviderNotImplementedError, RuntimeError, ConfigFailure),
    (PathEscapeError, ValueError, ConfigFailure),
    (DecisionError, ValueError, ConfigFailure),
    # --- ExecutionFailure：运行时执行 ---
    (StateValidationError, ValueError, ExecutionFailure),
    (RecursionLimitError, RuntimeError, ExecutionFailure),
    (NodeOutputError, RuntimeError, ExecutionFailure),
    (ToolLoopError, RuntimeError, ExecutionFailure),
    (ToolLoopLimitError, ToolLoopError, ExecutionFailure),
    (UnknownToolError, ToolLoopError, ExecutionFailure),
    (PatchApplyError, RuntimeError, ExecutionFailure),
    (SamplingError, RuntimeError, ExecutionFailure),
    # --- ProtocolFailure：调试 / 传输协议 ---
    (DAPError, RuntimeError, ProtocolFailure),
    (CDPError, RuntimeError, ProtocolFailure),
    # --- StorageFailure：存储 / 锁 / 会话 / 工件 ---
    (StoreError, RuntimeError, StorageFailure),
    (LockTimeoutError, StoreError, StorageFailure),
    (ThreadConflictError, StoreError, StorageFailure),
    (StateTooLargeError, StoreError, StorageFailure),
    (ThreadIdError, ValueError, StorageFailure),
    (TenantIdError, ValueError, StorageFailure),
    (UnsafePathError, ValueError, StorageFailure),
    (ArtifactCommitError, RuntimeError, StorageFailure),
    (ArtifactPathError, RuntimeError, StorageFailure),
    (SessionError, RuntimeError, StorageFailure),
    (ThreadNotFoundError, SessionError, StorageFailure),
    (ThreadStateError, SessionError, StorageFailure),
    (RecoverRefusedError, ThreadStateError, StorageFailure),
    # --- ExternalServiceFailure：LLM transport / provider 登录 ---
    (LLMError, RuntimeError, ExternalServiceFailure),
    (LLMTransientError, LLMError, ExternalServiceFailure),
    (LLMPermanentError, LLMError, ExternalServiceFailure),
    (LLMResponseError, LLMError, ExternalServiceFailure),
    (ProviderLoginError, RuntimeError, ExternalServiceFailure),
    (LoginBackendError, RuntimeError, ExternalServiceFailure),
    # --- 插件子系统（ADR 21 §8.1）：根 + 8 个固定错误码子类 ---
    (PluginError, LoopGraphError, LoopGraphError),
    (PluginValidationError, PluginError, ConfigFailure),
    (PluginPathError, PluginError, ConfigFailure),
    (PluginNotFoundError, PluginError, ConfigFailure),
    (PluginDisabledError, PluginError, ConfigFailure),
    (PluginIntegrityError, PluginError, ConfigFailure),
    (PluginReloadError, PluginError, ExecutionFailure),
    (PluginApiVersionError, PluginError, ConfigFailure),
    (PluginSupersededError, PluginError, ConfigFailure),
)

#: 构造参数不是单条消息的异常。
FACTORIES: dict[type[BaseException], Callable[[], BaseException]] = {
    SamplingError: lambda: SamplingError("采样失败", index=0),
    ArtifactCommitError: lambda: ArtifactCommitError(("dirty.txt",)),
    UnknownToolError: lambda: UnknownToolError("missing-tool"),
    PluginError: lambda: PluginError("VALIDATION", "boom"),
}

IDS = [cls.__name__ for cls, _, _ in CASES]


def _make(cls: type[BaseException]) -> BaseException:
    """用最小合法参数实例化异常（不触发任何业务逻辑）。"""
    factory = FACTORIES.get(cls)
    return factory() if factory is not None else cls("boom")


@pytest.mark.parametrize(("cls", "old_base", "category"), CASES, ids=IDS)
def test_exception_hangs_on_unified_hierarchy(
    cls: type[BaseException], old_base: type[BaseException], category: type[BaseException]
) -> None:
    """每个异常同时是旧基类、框架根与对应分类的实例。"""
    assert issubclass(cls, old_base)
    assert issubclass(cls, LoopGraphError)
    assert issubclass(cls, category)

    exc = _make(cls)
    assert isinstance(exc, old_base)
    assert isinstance(exc, LoopGraphError)
    assert isinstance(exc, category)


@pytest.mark.parametrize(("cls", "old_base", "category"), CASES, ids=IDS)
def test_legacy_except_still_catches(
    cls: type[BaseException], old_base: type[BaseException], category: type[BaseException]
) -> None:
    """旧式 except（原第一基类、以及最底层的 ValueError/RuntimeError/Exception）仍然生效。"""
    bases: list[type[BaseException]] = [old_base, LoopGraphError, category]
    if issubclass(cls, ValueError):
        bases.append(ValueError)
    elif issubclass(cls, RuntimeError):
        bases.append(RuntimeError)
    else:
        # PluginError 直接挂 LoopGraphError（不继承内建 ValueError/RuntimeError）。
        bases.append(Exception)
    for base in dict.fromkeys(bases):
        with pytest.raises(base):
            raise _make(cls)


def test_categories_are_plain_markers_under_root() -> None:
    """分类标记只挂在根下：不互相继承、不改变内建异常。"""
    for category in ROOTS - {LoopGraphError}:
        assert issubclass(category, LoopGraphError)
        assert category.__bases__ == (LoopGraphError,)
    assert LoopGraphError.__bases__ == (Exception,)
    assert not issubclass(ValueError, LoopGraphError)
    assert not issubclass(RuntimeError, LoopGraphError)


def test_hierarchy_covers_every_framework_exception() -> None:
    """全仓已声明的框架异常恰好是表中的类 + 根与分类：新增异常必须登记。"""
    declared: set[type[BaseException]] = set()
    stack: list[type[BaseException]] = [Exception]
    while stack:
        for sub in stack.pop().__subclasses__():
            if sub.__module__.split(".")[0] != "loop_graph_core" or sub in declared:
                continue
            declared.add(sub)
            stack.append(sub)

    expected = {cls for cls, _, _ in CASES} | ROOTS
    assert declared == expected
