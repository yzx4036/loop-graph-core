"""通用 state 容器：浅合并、可选 reducer、上限 / 枚举 / 未知键校验。

设计口径：

- 不定义任何业务键（下游用 TypedDict 或普通 Mapping 自行描述）；
- 节点返回 partial dict，`merge_state` 按键合并（有 reducer 的键走 reducer），
  引擎在合并前立刻 `validate_state`，超限即失败而不是静默截断；
- `limits`：`{键: 列表最大长度}`；`enums`：`{键: 合法取值元组}`；
  `allowed_keys`：合法键集合（None = 不限制），都由调用方注入；
- `reducers`：`{键: (旧值, 新值) -> 合并值}`；没有 reducer 的键是整键覆盖。
  TypedDict 里 `Annotated[T, reducer]` 的写法可由 `extract_reducers` 提取，
  与 bugfix-loop 的 `Annotated[list, operator.add]` 语义一致。

提取自 game-design-workbench `graph/state.py`：去掉了 PlannerState 的业务键、
固定 LIST_LIMITS / ENUMS 与 weakest3 / sim_stats 等业务专项校验；
reducer 与未知键校验参考 bugfix-loop `state.py` / `minigraph.py`。
"""

from __future__ import annotations

import typing
from collections.abc import Callable, Mapping
from typing import Annotated, Any, get_args, get_origin, get_type_hints

from ..errors import ExecutionFailure

#: 归并函数：`(旧值, 新值) -> 合并值`。
ReducerFn = Callable[[Any, Any], Any]


class StateValidationError(ValueError, ExecutionFailure):
    """state 违反 schema：超上限、非法枚举、未知键等。"""


def validate_state(
    state: Mapping[str, Any],
    *,
    limits: Mapping[str, int] | None = None,
    enums: Mapping[str, tuple[str, ...]] | None = None,
    allowed_keys: Mapping[str, Any] | frozenset[str] | set[str] | tuple[str, ...] | None = None,
) -> None:
    """校验 state：未知键、列表上限与枚举取值。

    - `allowed_keys`：给定时，state 的键必须全部在集合内（未知键即失败）；
    - `limits`：键存在时必须是列表，且长度不超过上限；
    - `enums`：键存在时取值必须在合法元组内。

    只校验、不修改；不合法即抛 `StateValidationError`。默认不限制键、不校验业务键。
    """
    if allowed_keys is not None:
        unknown = sorted(set(state) - set(allowed_keys))
        if unknown:
            raise StateValidationError(f"未知 state 键：{unknown}")

    for key, limit in (limits or {}).items():
        if key not in state:
            continue
        value = state[key]
        if not isinstance(value, list):
            raise StateValidationError(f"{key} 必须是列表，实际 {type(value).__name__}")
        if len(value) > limit:
            raise StateValidationError(f"{key} 超上限：{len(value)} > {limit}")

    for key, allowed in (enums or {}).items():
        if key in state and state[key] not in allowed:
            raise StateValidationError(f"{key} 非法取值：{state[key]!r}，合法值 {allowed}")


def merge_state(
    state: Mapping[str, Any],
    partial: Mapping[str, Any] | None,
    *,
    reducers: Mapping[str, ReducerFn] | None = None,
) -> dict[str, Any]:
    """合并节点返回的 partial dict，返回新 dict（不修改入参）。

    - 有 reducer 的键：键已存在时 `reducer(旧值, 新值)`，否则直接取新值；
    - 其余键：整键覆盖（`dict.update` 语义）；
    - partial 为 None 视为空更新。

    不做校验：调用方（引擎）在合并前立刻 `validate_state`，保证上限在写入路径上强制。
    """
    merged: dict[str, Any] = dict(state)
    if not partial:
        return merged
    for key, value in partial.items():
        reducer = reducers.get(key) if reducers else None
        if reducer is not None and key in merged:
            merged[key] = reducer(merged[key], value)
        else:
            merged[key] = value
    return merged


def extract_reducers(schema: type) -> dict[str, ReducerFn]:
    """从 TypedDict schema 提取 `Annotated[T, reducer]` 字段的归并函数。

    与 bugfix-loop `minigraph._extract_reducers` 同口径：只认 `Annotated` 元数据里
    可调用的对象；没有 reducer 的字段不出现。schema 不是 TypedDict 时返回空表。
    """
    try:
        hints = get_type_hints(schema, include_extras=True)
    except (NameError, TypeError):
        return {}
    reducers: dict[str, ReducerFn] = {}
    for name, tp in hints.items():
        if get_origin(tp) is Annotated:
            for meta in get_args(tp)[1:]:
                if callable(meta):
                    reducers[name] = meta
    return reducers


def schema_keys(schema: type) -> frozenset[str]:
    """TypedDict schema 声明的键集合（未知键校验用）；非 TypedDict 返回空集合。"""
    annotations = getattr(schema, "__annotations__", None)
    if not isinstance(annotations, Mapping):
        return frozenset()
    return frozenset(str(name) for name in annotations)


def typed_dict(name: str, annotations: Mapping[str, Any]) -> type:
    """动态构造 `TypedDict`（`total=False`）：供 LangGraph 通道 schema 等场景使用。"""
    return typing.TypedDict(name, dict(annotations), total=False)  # type: ignore[operator]
