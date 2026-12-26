from __future__ import annotations

from loop_graph_core.graph import GraphSpec, compile_graph


def build_outline(state):
    topic = str(state.get("topic", "未命名"))
    return {
        "outline": [f"{topic} - 背景", f"{topic} - 方案", f"{topic} - 下一步"],
        "status": "done",
    }


def build_spec() -> GraphSpec:
    """返回图定义（不编译）。"""
    return GraphSpec(
        entry="outline",
        nodes={"outline": build_outline},
        edges={"outline": "END"},
    )


def run(topic: str) -> dict:
    """最小产品的一次运行：编译 + 执行。"""
    return compile_graph(build_spec(), max_steps=10).invoke({"topic": topic})
