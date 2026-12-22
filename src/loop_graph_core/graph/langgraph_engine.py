"""LangGraph 适配器：把 `GraphSpec` 编译成真正的 LangGraph `StateGraph`。

设计口径（与 GDW 的 M5 spike 结论对应）：

- **图拓扑与调度交给 LangGraph**：节点、静态边、条件边、入口、recursion_limit
  都由 LangGraph 执行；
- **state 语义仍由本框架拥有**：LangGraph 侧只有一个 `data` 通道，节点包装器在
  调用前后完成「入参深拷贝、partial 校验、reducer 合并、phase/events 记账」，
  与 minigraph 逐语义一致（parity 由 `tests/test_engine_parity.py` 锁定）；
- **异常面**：LangGraph 的 `GraphRecursionError` 映射为本框架的
  `RecursionLimitError("recursion_limit")`，并把最后合并 state 挂到 `exc.state`
  （LangGraph 原生不携带失败现场）。

这样既保留 LangGraph 的执行器与未来能力（checkpointer / interrupt 等），
又不把本框架的 state 契约外包给引擎。`langgraph` 只在真正编译时导入：
仅用 minigraph 的下游不为重依赖付启动成本。
"""

from __future__ import annotations

import contextlib
import copy
import importlib.util
from collections.abc import Mapping
from typing import Any, TypedDict

from .compiled import CompiledGraph
from .minigraph_engine import ENGINE_OWNED_KEYS, EVENTS_TAIL, RecursionLimitError
from .spec import END, GraphSpec, GraphSpecError
from .state import (
    ReducerFn,
    StateValidationError,
    merge_state,
    validate_state,
)

#: 是否安装了 langgraph（只探测 spec，不 import：保持包导入轻量）。
HAS_LANGGRAPH = importlib.util.find_spec("langgraph") is not None

_INSTALL_HINT = "langgraph 未安装：pip install 'loop-graph-core[langgraph]' 或改用 LOOP_ENGINE=minigraph"


class _LoopChannel(TypedDict, total=False):
    """LangGraph 通道：整份 state 放在一个键里，合并语义由本框架负责。"""

    data: dict[str, Any]


def _langgraph_modules():
    """真正用到时才导入 langgraph；未安装时给出明确安装提示。"""
    if not HAS_LANGGRAPH:
        raise RuntimeError(_INSTALL_HINT)
    from langgraph.errors import GraphRecursionError
    from langgraph.graph import END as LG_END
    from langgraph.graph import StateGraph

    return GraphRecursionError, LG_END, StateGraph


def compile_langgraph(
    spec: GraphSpec,
    *,
    max_steps: int,
    limits: Mapping[str, int] | None = None,
    enums: Mapping[str, tuple[str, ...]] | None = None,
    allowed_keys: Mapping[str, Any] | frozenset[str] | set[str] | tuple[str, ...] | None = None,
    reducers: Mapping[str, ReducerFn] | None = None,
) -> CompiledGraph:
    """把 `GraphSpec` 编译成 LangGraph 执行器（返回统一的 `CompiledGraph`）。

    `max_steps` 是缺省 recursion 预算；`invoke(config={"recursion_limit": n})`
    可覆盖。其余参数与 `run_graph` 同义。
    """
    GraphRecursionError, LG_END, StateGraph = _langgraph_modules()

    events_tail = (limits or {}).get("events", EVENTS_TAIL)
    track: dict[str, Any] = {"state": {}}

    builder = StateGraph(_LoopChannel)
    for name, fn in spec.nodes.items():
        builder.add_node(
            name,
            _wrap_node(
                name,
                fn,
                limits=limits,
                enums=enums,
                allowed_keys=allowed_keys,
                reducers=reducers,
                events_tail=events_tail,
                track=track,
            ),
        )
    builder.set_entry_point(spec.entry)

    for source, target in spec.edges.items():
        builder.add_edge(source, LG_END if target == END else target)
    for source, router in spec.conditional_edges.items():
        builder.add_conditional_edges(
            source,
            _wrap_router(source, router, spec, LG_END),
            # 路由返回值先经本框架校验；END 两种写法都映射到 LangGraph 的哨兵。
            {**{name: name for name in spec.nodes}, END: LG_END, LG_END: LG_END},
        )
    for name in spec.nodes:
        if name not in spec.edges and name not in spec.conditional_edges:
            builder.add_edge(name, LG_END)

    compiled = builder.compile()

    def invoke(
        state: Mapping[str, Any], config: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        merged: dict[str, Any] = merge_state(state, None)
        try:
            validate_state(merged, limits=limits, enums=enums, allowed_keys=allowed_keys)
            track["state"] = dict(merged)
            run_config = dict(config or {})
            run_config.setdefault("recursion_limit", max_steps)
            final = compiled.invoke({"data": merged}, config=run_config)
        except BaseException as exc:
            _attach_state(exc, track.get("state") or merged)
            if isinstance(exc, GraphRecursionError):
                # 异常类型映射：下游只认本框架的 RecursionLimitError / recursion_limit。
                error = RecursionLimitError("recursion_limit")
                _attach_state(error, track.get("state") or merged)
                raise error from exc
            raise
        return dict(final.get("data") or {})

    return CompiledGraph(engine="langgraph", _invoke=invoke, node_count=len(spec.nodes))


def _wrap_node(
    name: str,
    fn: Any,
    *,
    limits: Mapping[str, int] | None,
    enums: Mapping[str, tuple[str, ...]] | None,
    allowed_keys: Mapping[str, Any] | frozenset[str] | set[str] | tuple[str, ...] | None,
    reducers: Mapping[str, ReducerFn] | None,
    events_tail: int,
    track: dict[str, Any],
):
    """包装节点：复刻 minigraph 的 phase/深拷贝/校验/合并/events 记账。"""

    def wrapped(channel: Mapping[str, Any]) -> dict[str, Any]:
        current = dict(channel.get("data") or {})
        current["phase"] = name
        # 失败现场：与 minigraph 一致，异常时 exc.state 是「合并前、phase=当前节点」。
        track["state"] = dict(current)
        partial = fn(copy.deepcopy(current))
        if partial:
            reserved = sorted(set(ENGINE_OWNED_KEYS) & set(partial))
            if reserved:
                raise StateValidationError(f"{reserved} 由引擎维护，节点不得返回")
            validate_state(partial, limits=limits, enums=enums, allowed_keys=allowed_keys)
        merged = merge_state(current, partial, reducers=reducers)
        merged["phase"] = name
        events = list(merged.get("events", ()))
        events.append(name)
        merged["events"] = events[-events_tail:]
        track["state"] = merged
        return {"data": merged}

    return wrapped


def _wrap_router(source: str, router: Any, spec: GraphSpec, lg_end: str):
    """包装路由：先按 minigraph 口径校验目标，再把 END 映射成 LangGraph 的哨兵。"""

    def routed(channel: Mapping[str, Any]) -> str:
        state = dict(channel.get("data") or {})
        nxt = router(copy.deepcopy(state))
        if nxt != END and nxt not in spec.nodes:
            raise GraphSpecError(f"路由到未知节点：{source!r} -> {nxt!r}")
        return lg_end if nxt == END else nxt

    return routed


def _attach_state(exc: BaseException, state: Mapping[str, Any]) -> None:
    """把最后合并 state 挂到异常上（冻结异常等不可写则放弃，与 minigraph 同口径）。"""
    with contextlib.suppress(Exception):
        exc.state = dict(state)  # type: ignore[attr-defined]


__all__ = ["HAS_LANGGRAPH", "compile_langgraph"]
