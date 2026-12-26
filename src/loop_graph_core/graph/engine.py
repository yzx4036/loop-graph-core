"""引擎解析与统一编译入口：LangGraph 优先，minigraph 零依赖降级。

`LOOP_ENGINE` 可强制 `minigraph` / `langgraph`；未设置时自动选择
（装了 langgraph 用 langgraph，否则 minigraph）。与 bugfix-loop 的
`BUGFIX_ENGINE` 同口径：非法值或强制未安装的引擎都是明确错误，不静默降级。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from .compiled import CompiledGraph
from .langgraph_engine import HAS_LANGGRAPH, compile_langgraph
from .minigraph_engine import run_graph
from .spec import GraphSpec
from .state import ReducerFn

#: 合法引擎名。
ENGINES = ("minigraph", "langgraph")
#: 强制引擎的环境变量（未设置 = 自动选择）。
ENGINE_ENV = "LOOP_ENGINE"

_INSTALL_HINT = "install it with: pip install 'loop-graph-core[langgraph]'"


def resolve_engine(env: Mapping[str, str] | None = None) -> str:
    """解析本次使用的引擎名（`minigraph` / `langgraph`）。

    显式错误：未知值抛 `ValueError`；强制 langgraph 但未安装抛 `RuntimeError`。
    """
    source = os.environ if env is None else env
    requested = (source.get(ENGINE_ENV) or "").strip().lower()
    if not requested:
        return "langgraph" if HAS_LANGGRAPH else "minigraph"
    if requested not in ENGINES:
        raise ValueError(f"未知 {ENGINE_ENV}：{requested!r}（合法值：{', '.join(ENGINES)}）")
    if requested == "langgraph" and not HAS_LANGGRAPH:
        raise RuntimeError(f"{ENGINE_ENV}=langgraph 但 langgraph 未安装；{_INSTALL_HINT}")
    return requested


def compile_graph(
    spec: GraphSpec,
    *,
    max_steps: int,
    engine: str | None = None,
    limits: Mapping[str, int] | None = None,
    enums: Mapping[str, tuple[str, ...]] | None = None,
    allowed_keys: Mapping[str, Any] | frozenset[str] | set[str] | tuple[str, ...] | None = None,
    reducers: Mapping[str, ReducerFn] | None = None,
) -> CompiledGraph:
    """把 `GraphSpec` 编译成统一执行器（引擎由 `engine` 或 `LOOP_ENGINE` 决定）。

    - langgraph：真正的 LangGraph `StateGraph`，本框架在包装器里保持 state 语义；
    - minigraph：本包零依赖执行器，语义是 parity 的基准。

    `max_steps` 是缺省 recursion 预算，`invoke(config={"recursion_limit": n})` 可覆盖。
    """
    name = engine or resolve_engine()
    # 编译时固定 callable 集合：复制一份冻结的 GraphSpec，后续源 spec / manager 变化不影响已编译图。
    compiled_spec = GraphSpec(
        entry=spec.entry,
        nodes=dict(spec.nodes),
        edges=dict(spec.edges),
        conditional_edges=dict(spec.conditional_edges),
        parallel_edges=dict(spec.parallel_edges),
    )
    if name == "langgraph":
        return compile_langgraph(
            compiled_spec,
            max_steps=max_steps,
            limits=limits,
            enums=enums,
            allowed_keys=allowed_keys,
            reducers=reducers,
        )
    if name == "minigraph":

        def invoke(
            state: Mapping[str, Any], config: Mapping[str, Any] | None = None
        ) -> dict[str, Any]:
            limit = (config or {}).get("recursion_limit", max_steps)
            return run_graph(
                compiled_spec,
                state,
                max_steps=int(limit),
                limits=limits,
                enums=enums,
                allowed_keys=allowed_keys,
                reducers=reducers,
            )

        return CompiledGraph(engine="minigraph", _invoke=invoke, node_count=len(compiled_spec.nodes))
    raise ValueError(f"未知引擎：{name!r}（合法值：{', '.join(ENGINES)}）")
