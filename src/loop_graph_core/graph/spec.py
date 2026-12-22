"""图规格：纯数据描述 entry / nodes / edges / conditional_edges。

规格是单一真源：执行器只读它，不反向依赖引擎；构造期校验引用完整，把
「entry 不存在」「边指向未知节点」「同一节点两种出边」等错误挡在运行之前。

提取自 game-design-workbench `graph/spec.py`：只保留通用数据模型、
recursion 预算公式；业务节点与路由函数不进入本包。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..errors import ConfigFailure

#: 终点哨兵：边指向它表示结束。
END = "END"

#: 节点函数：读 state，返回 partial dict（或 None 表示不更新）。
NodeFn = Callable[[Mapping[str, Any]], Mapping[str, Any] | None]
#: 路由函数：读 state，返回下一节点名或 END。
RouterFn = Callable[[Mapping[str, Any]], str]


class GraphSpecError(ValueError, ConfigFailure):
    """图规格非法：引用缺失、同一节点双出边、路由到未知节点等。"""


@dataclass(frozen=True)
class GraphSpec:
    """一张图：入口节点、节点表、静态边与条件边。

    - `edges`：`源节点 -> 目标节点|END` 的静态边；
    - `conditional_edges`：`源节点 -> 路由函数`，运行时按 state 选路；
    - 同一节点不得同时出现在两种出边表里（路由二义）。
    """

    entry: str
    nodes: Mapping[str, NodeFn]
    edges: Mapping[str, str] = field(default_factory=dict)
    conditional_edges: Mapping[str, RouterFn] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # END 是保留哨兵：只能出现在边的目标位，不能当节点名或入口。
        if END in self.nodes:
            raise GraphSpecError(f"节点名不得使用保留哨兵 {END!r}")
        if self.entry == END:
            raise GraphSpecError(f"entry 不得为保留哨兵 {END!r}")
        if self.entry not in self.nodes:
            raise GraphSpecError(f"entry 节点不存在：{self.entry!r}，已注册节点 {sorted(self.nodes)}")

        for source, target in self.edges.items():
            if source not in self.nodes:
                raise GraphSpecError(f"静态边源节点不存在：{source!r}")
            if target != END and target not in self.nodes:
                raise GraphSpecError(f"静态边指向未知节点：{source!r} -> {target!r}")

        for source in self.conditional_edges:
            if source not in self.nodes:
                raise GraphSpecError(f"条件边源节点不存在：{source!r}")

        both = sorted(set(self.edges) & set(self.conditional_edges))
        if both:
            raise GraphSpecError(f"同一节点不得同时有静态边与条件边：{both}")


# --- 预算 --------------------------------------------------------------------


def longest_path(n: int, g: int) -> int:
    """单次 invoke 的最长路径 L(N,G) = (N+1)(G+4) + N + 7。

    来源仓的推导：前缀 6 + (N+1) 个 generate 块 ×（G 次重试 + simulate +
    evidence + review）+ N 次 revise + 收尾 1；N=3、G=3 → 38。
    公式本身与领域无关，保留为框架的预算工具。
    """
    return (n + 1) * (g + 4) + n + 7


def recursion_limit(n: int, g: int) -> int:
    """引擎步数上限 = L + 6（resume 的短路径留余量）；默认 44，上限 122。"""
    return longest_path(n, g) + 6
