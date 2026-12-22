"""minigraph 执行器：单线程 BSP 超步执行 spec（零依赖默认降级引擎）。

一个超步（superstep）：当前 frontier 的全部节点各跑一次（按节点名升序、读同一
快照，彼此看不到对方的写入），收集 partial 后统一按名序经 reducer 合并进 state，
合并结果校验后算出下一 frontier（所有节点后继的并集，去重）。每个超步计 1 步
递归预算（不是每个节点 1 步，fan-out 因此更宽）。

支持条件边、环与自环、fan-out/fan-in、partial 合并、reducer、最大步数；
**不支持**子图 / interrupt（规格里根本没有这些概念，出现即不在本引擎能力内）。

提取自 game-design-workbench `graph/minigraph_engine.py`：import 改到本包，
`run_graph` 增加可选 `limits` / `enums` / `allowed_keys` / `reducers` 透传，
并升级为 BSP 超步模型（并行分支契约见 docs/design/15-native-parallel-adr.md §2）。
"""

from __future__ import annotations

import contextlib
import copy
from collections.abc import Iterable, Mapping
from typing import Any

from ..errors import ExecutionFailure
from .spec import END, GraphSpec, GraphSpecError
from .state import (
    ReducerFn,
    StateValidationError,
    merge_state,
    validate_state,
)

#: 引擎专属键：节点不得在 partial 里返回（记账由引擎负责，便于 recover 复用 phase）。
#: `frontier` / `frontier_source` 是失败现场里的超步名单与产生它的已执行节点
#: （并行失败时供 recover 定位重放入口；见 session._replay_target）。
ENGINE_OWNED_KEYS = ("phase", "events", "frontier", "frontier_source")

#: `events` 环形的缺省保留条数；调用方可通过 `limits["events"]` 覆盖。
EVENTS_TAIL = 50


class RecursionLimitError(RuntimeError, ExecutionFailure):
    """超过最大步数。错误码 `recursion_limit` 供下游写进 failure.json。"""


def apply_superstep(
    state: Mapping[str, Any],
    writes: Iterable[tuple[str, Mapping[str, Any] | None]],
    *,
    reducers: Mapping[str, ReducerFn] | None = None,
    limits: Mapping[str, int] | None = None,
    enums: Mapping[str, tuple[str, ...]] | None = None,
    allowed_keys: Mapping[str, Any] | frozenset[str] | set[str] | tuple[str, ...] | None = None,
    events_tail: int = EVENTS_TAIL,
) -> dict[str, Any]:
    """把一个超步的全部写入合并进 state，返回新 dict（不修改入参）。

    这是两个引擎共用的合并真源（minigraph 直接调用，LangGraph 适配器在超步落定时调用）：

    - 写入按**节点名升序**应用；同一超步内同一键的多次写入只保证按名序确定；
    - 同一个键被多个节点写入且**没有 reducer** → `StateValidationError`（整键覆盖语义下
      这是歧义写，整批拒绝，state 保持超步前的样子）；
    - 合并后立刻校验整份 state（`phase` / `events` 是引擎自有键，不参与该次校验）：
      reducer 累积后超上限同样失败，不静默截断；
    - `events` 追加本超步实际执行的节点（按名序执行顺序），`phase` 指向按名序最后执行的节点。
    """
    ordered = sorted(writes, key=lambda item: item[0])

    # 1) 先整批查歧义写，再动 state：错误现场恒为「本超步之前」的 state。
    writers: dict[str, list[str]] = {}
    for name, partial in ordered:
        if not partial:
            continue
        for key in partial:
            writers.setdefault(key, []).append(name)
    reducible = reducers or {}
    conflicts = sorted(key for key, names in writers.items() if len(names) > 1 and key not in reducible)
    if conflicts:
        raise StateValidationError(f"并行写同键但无 reducer：{conflicts}（同一超步被多个节点写入）")

    # 2) 按名序合并（有 reducer 的键依次 reducer(旧, 新)，其余整键覆盖）。
    merged: dict[str, Any] = dict(state)
    for _, partial in ordered:
        if partial:
            merged = merge_state(merged, partial, reducers=reducers)

    # 3) 记账：events 追加本超步执行的节点，phase 指向按名序最后执行的节点。
    executed = [name for name, _ in ordered]
    if executed:
        events = list(merged.get("events", ()))
        events.extend(executed)
        # 环形上限；0 或负值表示不保留事件（不能写成 events[-0:] = 全部）。
        merged["events"] = events[-events_tail:] if events_tail > 0 else []
        merged["phase"] = executed[-1]

    # 4) 合并后校验：reducer 累积结果同样受 limits / enums / allowed_keys 约束。
    validate_state(
        {key: value for key, value in merged.items() if key not in ENGINE_OWNED_KEYS},
        limits=limits,
        enums=enums,
        allowed_keys=allowed_keys,
    )
    return merged


def successors(spec: GraphSpec, name: str, state: Mapping[str, Any]) -> tuple[str, ...]:
    """一个节点的后继：并行边 / 条件路由 / 静态边，都没有则 END。

    路由函数与节点同属外部注入代码，同样只拿深拷贝，不得原地篡改引擎状态；
    路由到未知节点是规格错误（构造期查不到，运行期兜底）。
    """
    if name in spec.parallel_edges:
        return tuple(spec.parallel_edges[name])
    if name in spec.conditional_edges:
        nxt = spec.conditional_edges[name](copy.deepcopy(state))
        if nxt != END and nxt not in spec.nodes:
            raise GraphSpecError(f"路由到未知节点：{name!r} -> {nxt!r}")
        return (nxt,)
    if name in spec.edges:
        return (spec.edges[name],)
    return (END,)


def next_frontier(
    spec: GraphSpec, executed: Iterable[str], state: Mapping[str, Any]
) -> tuple[str, ...]:
    """一个超步之后的下一个 frontier：已执行节点后继的并集（去重、剔除 END）。

    两个引擎共用：minigraph 用它推进 frontier，LangGraph 适配器在失败现场用它
    还原「失败超步的 frontier」。
    """
    targets: set[str] = set()
    for name in sorted(set(executed)):
        for target in successors(spec, name, state):
            if target != END:
                targets.add(target)
    return tuple(sorted(targets))


def run_graph(
    spec: GraphSpec,
    state: Mapping[str, Any],
    *,
    max_steps: int,
    limits: Mapping[str, int] | None = None,
    enums: Mapping[str, tuple[str, ...]] | None = None,
    allowed_keys: Mapping[str, Any] | frozenset[str] | set[str] | tuple[str, ...] | None = None,
    reducers: Mapping[str, ReducerFn] | None = None,
) -> dict[str, Any]:
    """从 `spec.entry` 起按超步执行，直到 frontier 为空；返回最终 state（不修改入参）。

    `max_steps` 是本次 invoke 允许执行的超步数；第 `max_steps + 1` 个超步要开始时
    抛 `RecursionLimitError("recursion_limit")`，绝不静默截断。

    `limits` / `enums` / `allowed_keys` 原样透传给 `validate_state`（对初始 state、
    每个节点的 partial、以及每个超步合并后的 state 都生效）；`events` 的环形上限取
    `limits["events"]`，缺省 50。`reducers` 参与 `merge_state`（`events` 与 `phase`
    由引擎维护，reducer 对它们不生效）。

    异常上会附带最后的 state（`exc.state`，尽力而为）：CLI 据此落失败检查点，
    不丢失已完成超步的进度。失败发生在某个超步内（节点异常或合并失败）时，
    `exc.state["frontier"]` 记录该超步的节点名单、`exc.state["frontier_source"]` 记录
    产生它的上一超步已执行节点（recover 据此定位重放入口，不靠反查）；两者是引擎记账键，
    在每次 invoke 开始时被清掉（不参与 allowed_keys 校验）。
    """
    frontier: tuple[str, ...] = (spec.entry,)
    # 产生当前 frontier 的上一超步节点（失败现场记录用：recover 不能靠 frontier 反查）。
    origin: tuple[str, ...] = ()
    steps = 0
    events_tail = (limits or {}).get("events", EVENTS_TAIL)
    merged: dict[str, Any] = merge_state(state, None)
    # 失败现场里的 frontier / frontier_source 只在一次失败之内有效：重入时先清掉。
    merged.pop("frontier", None)
    merged.pop("frontier_source", None)
    # 出错节点的名字：异常现场里 phase 指向它（与旧引擎逐步执行时一致）。
    failing: str | None = None
    # 本超步尚未落定时的 frontier 与其来源：失败现场据此记录待重放的超步。
    pending: tuple[str, ...] | None = None
    pending_origin: tuple[str, ...] = ()

    try:
        # 入口校验与超步后校验同口径：引擎自有键（phase/events/frontier…）不参与
        # allowed_keys / limits / enums 校验（它们是引擎记账，不是业务键，G01）。
        validate_state(
            {key: value for key, value in merged.items() if key not in ENGINE_OWNED_KEYS},
            limits=limits,
            enums=enums,
            allowed_keys=allowed_keys,
        )
        while frontier:
            if steps >= max_steps:
                raise RecursionLimitError("recursion_limit")
            steps += 1
            pending = frontier
            pending_origin = origin

            # 1) 全量执行当前 frontier：所有节点读同一快照（phase=自身名），互不可见。
            snapshot = merged
            writes: list[tuple[str, Mapping[str, Any] | None]] = []
            for name in sorted(frontier):
                view = dict(snapshot)
                view["phase"] = name
                failing = name
                partial = spec.nodes[name](copy.deepcopy(view))
                if partial:
                    reserved = sorted(set(ENGINE_OWNED_KEYS) & set(partial))
                    if reserved:
                        raise StateValidationError(f"{reserved} 由引擎维护，节点不得返回")
                    # 只校验节点写出的键：合并是整键替换，未触碰的键在写入时已校验。
                    validate_state(partial, limits=limits, enums=enums, allowed_keys=allowed_keys)
                writes.append((name, partial))
            failing = None

            # 2) 统一合并 + 记账 + 校验（与 LangGraph 适配器共用同一合并真源）。
            merged = apply_superstep(
                merged,
                writes,
                reducers=reducers,
                limits=limits,
                enums=enums,
                allowed_keys=allowed_keys,
                events_tail=events_tail,
            )
            pending = None  # 本超步已落定：后续失败（路由等）不再重放它

            # 3) 下一 frontier：本超步所有节点后继的并集（去重、剔除 END）。
            origin = frontier
            frontier = next_frontier(spec, frontier, merged)
    except BaseException as exc:
        # 失败检查点不能丢进度：把最后的 state 挂到异常上（冻结异常等不可写则放弃）。
        snapshot_state = dict(merged)
        if failing is not None:
            snapshot_state["phase"] = failing
        if pending is not None:
            # 半超步失败：记录待重放的超步与其来源，recover 时整批重入（兄弟分支写入作废）。
            snapshot_state["frontier"] = list(pending)
            snapshot_state["frontier_source"] = list(pending_origin)
        with contextlib.suppress(Exception):
            exc.state = snapshot_state  # type: ignore[attr-defined]
        raise

    return merged


__all__ = [
    "ENGINE_OWNED_KEYS",
    "EVENTS_TAIL",
    "RecursionLimitError",
    "apply_superstep",
    "next_frontier",
    "run_graph",
    "successors",
]
