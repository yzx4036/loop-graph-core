"""minigraph 执行器：单线程顺序执行 spec（零依赖默认降级引擎）。

每步：`phase = current` → 调节点 → 浅合并 / reducer → `validate_state` → 路由 → 步数 +1。
支持条件边、环与自环、partial 合并、reducer、最大步数；**不支持**并行 / 子图 / interrupt
（规格里根本没有这些概念，出现即不在本引擎能力内）。

提取自 game-design-workbench `graph/minigraph_engine.py`：import 改到本包，
`run_graph` 增加可选 `limits` / `enums` / `allowed_keys` / `reducers` 透传。
"""

from __future__ import annotations

import contextlib
import copy
from collections.abc import Mapping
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
ENGINE_OWNED_KEYS = ("phase", "events")

#: `events` 环形的缺省保留条数；调用方可通过 `limits["events"]` 覆盖。
EVENTS_TAIL = 50


class RecursionLimitError(RuntimeError, ExecutionFailure):
    """超过最大步数。错误码 `recursion_limit` 供下游写进 failure.json。"""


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
    """从 `spec.entry` 起执行，直到 END；返回合并后的最终 state（不修改入参）。

    `max_steps` 是本次 invoke 允许执行的节点次数；第 `max_steps + 1` 次要执行时
    抛 `RecursionLimitError("recursion_limit")`，绝不静默截断。

    `limits` / `enums` / `allowed_keys` 原样透传给 `validate_state`（对初始 state 与
    每个节点的 partial 都生效）；`events` 的环形上限取 `limits["events"]`，缺省 50。
    `reducers` 参与 `merge_state`（`events` 与 `phase` 由引擎维护，reducer 对它们不生效）。

    异常上会附带最后的合并 state（`exc.state`，尽力而为）：CLI 据此落失败检查点，
    不丢失已完成节点的进度。
    """
    current = spec.entry
    steps = 0
    events_tail = (limits or {}).get("events", EVENTS_TAIL)
    merged: dict[str, Any] = merge_state(state, None)

    try:
        validate_state(merged, limits=limits, enums=enums, allowed_keys=allowed_keys)
        while current != END:
            if steps >= max_steps:
                raise RecursionLimitError("recursion_limit")
            steps += 1

            # phase 由引擎维护：节点可以读到当前节点名，但不能覆盖它。
            # 防御性深拷贝：节点对入参的原地修改不得影响引擎状态，
            # partial 是唯一允许的更新通道。
            merged["phase"] = current
            partial = spec.nodes[current](copy.deepcopy(merged))
            if partial:
                reserved = sorted(set(ENGINE_OWNED_KEYS) & set(partial))
                if reserved:
                    raise StateValidationError(f"{reserved} 由引擎维护，节点不得返回")
                # 只校验节点写出的键：合并是整键替换，未触碰的键在写入时已校验。
                validate_state(partial, limits=limits, enums=enums, allowed_keys=allowed_keys)
            merged = merge_state(merged, partial, reducers=reducers)
            merged["phase"] = current

            # events 由引擎在节点成功后追加并环形截断（不使用调用方 reducer）。
            events = list(merged.get("events", ()))
            events.append(current)
            merged["events"] = events[-events_tail:]

            # 路由：条件边优先，其次静态边，否则 END。
            # 路由函数与节点同属外部注入代码，同样只拿副本，不得原地篡改引擎状态。
            if current in spec.conditional_edges:
                nxt = spec.conditional_edges[current](copy.deepcopy(merged))
            elif current in spec.edges:
                nxt = spec.edges[current]
            else:
                nxt = END

            if nxt != END and nxt not in spec.nodes:
                raise GraphSpecError(f"路由到未知节点：{current!r} -> {nxt!r}")
            current = nxt
    except BaseException as exc:
        # 失败检查点不能丢进度：把最后的合并 state 挂到异常上（冻结异常等不可写则放弃）。
        with contextlib.suppress(Exception):
            exc.state = dict(merged)  # type: ignore[attr-defined]
        raise

    return merged
