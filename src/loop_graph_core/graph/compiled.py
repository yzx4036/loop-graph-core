"""统一编译产物：两个引擎对外都是 `CompiledGraph.invoke(state, config)`。

`engine` 字段标明本次实际使用的引擎（`langgraph` / `minigraph`），
供 CLI 的 `engine` 子命令与结果 JSON 回显；`node_count` 是可选的节点数，
只作为观测 span 的属性；调用方不应依赖具体实现类型。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..observability import span


@dataclass(frozen=True)
class CompiledGraph:
    """一张已编译的图：`invoke(state, config)` 返回合并后的最终 state。

    `config` 与 LangGraph 的 config 同形（本框架只认 `recursion_limit`）。
    `_invoke` 是引擎适配函数，不对外。
    """

    engine: str
    _invoke: Callable[[Mapping[str, Any], Mapping[str, Any] | None], dict[str, Any]] = field(repr=False)
    #: 节点数：只用于观测（span 属性），不参与执行语义。
    node_count: int | None = None

    def invoke(
        self,
        state: Mapping[str, Any],
        config: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """执行整张图；语义与 `run_graph` 一致（不修改入参 state）。"""
        attributes: dict[str, Any] = {"engine": self.engine}
        if self.node_count is not None:
            attributes["node_count"] = self.node_count
        with span("graph.invoke", **attributes):
            return self._invoke(state, config)
