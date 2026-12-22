"""LangGraph 适配器：把 `GraphSpec` 编译成真正的 LangGraph `StateGraph`。

设计口径（并行契约见 docs/design/15-native-parallel-adr.md §2）：

- **图拓扑与调度交给 LangGraph**：节点、静态边、条件边、并行多出边、入口、
  recursion_limit 都由 LangGraph 执行；`parallel_edges` 映射成同一源的多条原生出边，
  LangGraph 在同一 superstep 里并行跑全部目标，fan-in 由「多入边触发」天然去重；
- **state 语义仍由本框架拥有**：LangGraph 侧只有一个 `data` 通道，通道 reducer 按
  **超步批次**合并：同一 superstep 的全部写入按节点名升序经 reducer 合并（合并真源是
  `minigraph_engine.apply_superstep`），合并后校验并追加 `events` / `phase` 记账，
  与 minigraph 逐语义一致（parity 由 `tests/test_engine_parity.py` 锁定）；
- **异常面**：LangGraph 的 `GraphRecursionError` 映射为本框架的
  `RecursionLimitError("recursion_limit")`，并把最后合并 state 挂到 `exc.state`
  （LangGraph 原生不携带失败现场）。

批次识别：每个节点写出 `(批次号, 节点名, partial)`，批次号 = 通道里待落定批次的
批次号 + 1。同一 superstep 的全部节点读到同一个待落定批次、算出同一个批次号，
因此不依赖 LangGraph 的内部步数元数据；reducer 收到新批次号时先把上一批落定，
合并顺序与线程完成顺序无关。

`langgraph` 只在真正编译时导入：仅用 minigraph 的下游不为重依赖付启动成本。
"""

from __future__ import annotations

import contextlib
import copy
import importlib.util
from collections.abc import Mapping
from typing import Annotated, Any

from .compiled import CompiledGraph
from .minigraph_engine import ENGINE_OWNED_KEYS, EVENTS_TAIL, RecursionLimitError, apply_superstep
from .spec import END, GraphSpec, GraphSpecError
from .state import (
    ReducerFn,
    StateValidationError,
    merge_state,
    typed_dict,
    validate_state,
)

#: 是否安装了 langgraph（只探测 spec，不 import：保持包导入轻量）。
HAS_LANGGRAPH = importlib.util.find_spec("langgraph") is not None

_INSTALL_HINT = "langgraph 未安装：pip install 'loop-graph-core[langgraph]' 或改用 LOOP_ENGINE=minigraph"


class _BspBatch:
    """一个超步的写入批次（LangGraph `data` 通道值）。

    `base` 是批次之前的 state，`step` 是批次号，`writes` 是 `节点名 -> partial`。
    批次在下一批写入到来（或 invoke 收尾）时落定：按名序合并 + 记账 + 校验。
    """

    __slots__ = ("base", "step", "writes")

    def __init__(
        self,
        base: dict[str, Any],
        step: int,
        writes: dict[str, Mapping[str, Any] | None],
    ) -> None:
        self.base = base
        self.step = step
        self.writes = writes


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

    `max_steps` 是缺省 recursion 预算（一个 LangGraph superstep 计 1 步，与 minigraph
    的超步口径一致）；`invoke(config={"recursion_limit": n})` 可覆盖。其余参数与
    `run_graph` 同义。
    """
    GraphRecursionError, LG_END, StateGraph = _langgraph_modules()

    events_tail = (limits or {}).get("events", EVENTS_TAIL)
    track: dict[str, Any] = {"state": {}}

    def flush(batch: _BspBatch) -> dict[str, Any]:
        """落定一个批次：两引擎共用的合并真源。"""
        return apply_superstep(
            batch.base,
            list(batch.writes.items()),
            reducers=reducers,
            limits=limits,
            enums=enums,
            allowed_keys=allowed_keys,
            events_tail=events_tail,
        )

    def read(value: Any) -> dict[str, Any]:
        """通道值 → 当前 state（待落定批次先物化，不改写通道）。"""
        if not isinstance(value, _BspBatch):
            return dict(value or {})
        try:
            return flush(value)
        except BaseException as exc:
            _attach_state(exc, value.base)
            raise

    def reduce(prev: Any, write: Any) -> _BspBatch:
        """`data` 通道 reducer：按批次号分组；换批时先落定上一批。"""
        if not isinstance(write, tuple):
            # 初始输入注入：BinaryOperatorAggregate 的初值是空 dict，invoke 的
            # state 也经 operator 进来（不是直接设为通道值），这里直接当 base。
            return _BspBatch(dict(write) if isinstance(write, Mapping) else {}, 0, {})
        step, name, partial = write
        if not isinstance(prev, _BspBatch):
            prev = _BspBatch(dict(prev) if isinstance(prev, Mapping) else {}, 0, {})
        if step != prev.step:
            if step != prev.step + 1:
                raise RuntimeError(f"并行批次号不连续：{prev.step} -> {step}（超步语义被破坏）")
            try:
                base = flush(prev)
            except BaseException as exc:
                _attach_state(exc, prev.base)
                raise
            prev = _BspBatch(base, step, {})
        if name in prev.writes:
            raise StateValidationError(f"节点在一个超步内写入了两次：{name!r}")
        writes = dict(prev.writes)
        writes[name] = partial
        batch = _BspBatch(prev.base, prev.step, writes)
        # 供 recursion 失败现场使用：批内逐步物化。物化失败 = 半超步不可用：
        # track 回退到超步前现场，异常连带 base 上抛（#37 的原子性）。
        try:
            track["state"] = flush(batch)
        except BaseException as exc:
            track["state"] = dict(batch.base)
            if not hasattr(exc, "state"):
                _attach_state(exc, batch.base)
            raise
        return batch

    schema = typed_dict("_LoopChannel", {"data": Annotated[dict[str, Any], reduce]})
    builder = StateGraph(schema)
    for name, fn in spec.nodes.items():
        builder.add_node(
            name,
            _wrap_node(
                name,
                fn,
                read=read,
                track=track,
                limits=limits,
                enums=enums,
                allowed_keys=allowed_keys,
            ),
        )
    builder.set_entry_point(spec.entry)

    for source, target in spec.edges.items():
        builder.add_edge(source, LG_END if target == END else target)
    for source, targets in spec.parallel_edges.items():
        # fan-out = 同一源的多条原生出边（同一 superstep 并行执行全部目标）。
        if targets:
            for target in targets:
                builder.add_edge(source, target)
        else:
            builder.add_edge(source, LG_END)
    for source, router in spec.conditional_edges.items():
        builder.add_conditional_edges(
            source,
            _wrap_router(source, router, spec, LG_END, read=read, track=track),
            # 路由返回值先经本框架校验；END 两种写法都映射到 LangGraph 的哨兵。
            {**{name: name for name in spec.nodes}, END: LG_END, LG_END: LG_END},
        )
    for name in spec.nodes:
        if name not in spec.edges and name not in spec.conditional_edges and name not in spec.parallel_edges:
            builder.add_edge(name, LG_END)

    compiled = builder.compile()

    def invoke(
        state: Mapping[str, Any], config: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        merged: dict[str, Any] = merge_state(state, None)
        # 失败现场先指向本次入参：初始校验失败时 exc.state 必须是本次 state，
        # 不能取到同一个 CompiledGraph 上一轮 invoke 的终态。
        track["state"] = dict(merged)
        try:
            validate_state(merged, limits=limits, enums=enums, allowed_keys=allowed_keys)
            run_config = dict(config or {})
            run_config.setdefault("recursion_limit", max_steps)
            final = compiled.invoke({"data": merged}, config=run_config)
        except BaseException as exc:
            # 失败现场：合并/落定阶段的错误已经自带确定性 state，不覆盖。
            if not hasattr(exc, "state"):
                _attach_state(exc, track.get("state") or merged)
            if isinstance(exc, GraphRecursionError):
                # 异常类型映射：下游只认本框架的 RecursionLimitError / recursion_limit。
                error = RecursionLimitError("recursion_limit")
                _attach_state(error, track.get("state") or merged)
                raise error from exc
            raise
        return read(final.get("data"))

    return CompiledGraph(engine="langgraph", _invoke=invoke, node_count=len(spec.nodes))


def _wrap_node(
    name: str,
    fn: Any,
    *,
    read,
    track: dict[str, Any],
    limits: Mapping[str, int] | None,
    enums: Mapping[str, tuple[str, ...]] | None,
    allowed_keys: Mapping[str, Any] | frozenset[str] | set[str] | tuple[str, ...] | None,
):
    """包装节点：读 state（phase=自身名）、深拷贝入参、校验 partial，写出超步批次写入。"""

    def wrapped(channel: Mapping[str, Any]) -> dict[str, Any]:
        value = channel.get("data")
        step = value.step + 1 if isinstance(value, _BspBatch) else 1
        current = read(value)
        current["phase"] = name
        track["state"] = dict(current)
        try:
            partial = fn(copy.deepcopy(current))
            if partial:
                reserved = sorted(set(ENGINE_OWNED_KEYS) & set(partial))
                if reserved:
                    raise StateValidationError(f"{reserved} 由引擎维护，节点不得返回")
                validate_state(partial, limits=limits, enums=enums, allowed_keys=allowed_keys)
        except BaseException as exc:
            # 失败现场在失败节点自己的线程里挂载：并行兄弟节点也写 track，靠它取
            # phase 会有竞态；这里与 minigraph 一致，「超步开始前 state + phase=失败节点」。
            if not hasattr(exc, "state"):
                _attach_state(exc, current)
            raise
        return {"data": (step, name, partial)}

    return wrapped


def _wrap_router(source: str, router: Any, spec: GraphSpec, lg_end: str, *, read, track: dict[str, Any]):
    """包装路由：先按 minigraph 口径校验目标，再把 END 映射成 LangGraph 的哨兵。"""

    def routed(channel: Mapping[str, Any]) -> str:
        state = read(channel.get("data"))
        track["state"] = dict(state)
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
