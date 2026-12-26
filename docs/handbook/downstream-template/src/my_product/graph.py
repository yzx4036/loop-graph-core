from __future__ import annotations

from loop_graph_core.graph import GraphSpec, compile_graph


def build_outline(state):
    topic = str(state.get("topic", "未命名"))
    return {
        "outline": [f"{topic} - 背景", f"{topic} - 方案", f"{topic} - 下一步"],
        "status": "done",
    }


def build_graph():
    spec = GraphSpec(
        entry="outline",
        nodes={"outline": build_outline},
        edges={"outline": "END"},
    )
    return compile_graph(spec, max_steps=10)
