"""双引擎 parity：同一个 GraphSpec 在 minigraph 与 LangGraph 上语义一致。

判据（对应 GDW M5 spike 的四面）：

1. transition trace：节点调用序列一致；
2. 异常类型：recursion 超限两边都是 `RecursionLimitError("recursion_limit")`，
   且 `exc.state` 携带同样的失败现场；
3. resume：同一 state 重新 invoke（entry_mode 注入）结果一致（在 session 测试里覆盖）；
4. 副作用：原地修改隔离、逐步校验、未知键拒绝、reducer、phase/events 记账。

未安装 langgraph 时只跑 minigraph（离线基线不为重依赖变红）。
"""

from __future__ import annotations

import operator
from typing import Annotated, TypedDict

import pytest

from loop_graph_core.graph import (
    END,
    HAS_LANGGRAPH,
    GraphSpec,
    compile_graph,
    extract_reducers,
)

ENGINES = ["minigraph"] + (["langgraph"] if HAS_LANGGRAPH else [])


def run_scenario(build, *, init=None, max_steps=20, config=None, **options):
    """在每个可用引擎上跑同一场景，返回 (observations, final_states, traces)。"""
    observations = {}
    traces = {}
    for engine in ENGINES:
        trace: list[str] = []
        spec = build(trace)
        compiled = compile_graph(spec, max_steps=max_steps, engine=engine, **options)
        try:
            final = compiled.invoke(dict(init or {}), config=config)
            observations[engine] = {"final": final}
        except BaseException as exc:  # noqa: BLE001 - 比较的是类型与文案
            observations[engine] = {
                "error": type(exc).__name__,
                "message": str(exc),
                "state": getattr(exc, "state", None),
            }
        traces[engine] = trace
    return observations, traces


def assert_parity(observations, traces) -> None:
    first = ENGINES[0]
    for engine in ENGINES[1:]:
        assert observations[engine] == observations[first], f"{engine} 与 {first} 结果不一致"
        assert traces[engine] == traces[first], f"{engine} 与 {first} trace 不一致"


def test_linear_parity():
    def build(trace):
        def node(name):
            def run(state):
                trace.append(name)
                return {name: state.get(name, 0) + 1}

            return run

        return GraphSpec(
            entry="a",
            nodes={"a": node("a"), "b": node("b"), "c": node("c")},
            edges={"a": "b", "b": "c", "c": END},
        )

    observations, traces = run_scenario(build, init={"a": 0})
    assert_parity(observations, traces)
    assert traces[ENGINES[0]] == ["a", "b", "c"]


def test_conditional_branch_parity():
    def build(trace):
        def a(state):
            trace.append("a")
            return {"go": state.get("go", True)}

        def b(state):
            trace.append("b")
            return {"report": "b"}

        def c(state):
            trace.append("c")
            return {"report": "c"}

        return GraphSpec(
            entry="a",
            nodes={"a": a, "b": b, "c": c},
            conditional_edges={"a": lambda s: "b" if s.get("go") else "c"},
            edges={"b": END, "c": END},
        )

    for go in (True, False):
        observations, traces = run_scenario(build, init={"go": go})
        assert_parity(observations, traces)


def test_loop_and_events_parity():
    def build(trace):
        def bump(state):
            trace.append("bump")
            return {"n": state.get("n", 0) + 1}

        return GraphSpec(
            entry="bump",
            nodes={"bump": bump},
            conditional_edges={"bump": lambda s: "bump" if s.get("n", 0) < 3 else END},
        )

    observations, traces = run_scenario(build, init={"n": 0})
    assert_parity(observations, traces)
    final = observations[ENGINES[0]]["final"]
    assert final["n"] == 3
    assert final["events"] == ["bump", "bump", "bump"]
    assert final["phase"] == "bump"


def test_recursion_limit_parity():
    def build(trace):
        def loop(state):
            trace.append("loop")
            return {"n": state.get("n", 0) + 1}

        return GraphSpec(entry="loop", nodes={"loop": loop}, edges={"loop": "loop"})

    observations, traces = run_scenario(build, init={"n": 0}, max_steps=5)
    assert_parity(observations, traces)
    first = observations[ENGINES[0]]
    assert first["error"] == "RecursionLimitError"
    assert first["message"] == "recursion_limit"
    assert first["state"]["n"] == 5
    assert len(first["state"]["events"]) == 5


def test_in_place_mutation_isolation_parity():
    def build(trace):
        def mutate(state):
            trace.append("mutate")
            state["brief"]["mutated"] = True
            state["assumptions"].append("leak")
            return {"seen": dict(state["brief"])}

        return GraphSpec(entry="mutate", nodes={"mutate": mutate}, edges={"mutate": END})

    initial = {"brief": {"k": 1}, "assumptions": ["base"]}
    observations, traces = run_scenario(build, init=initial)
    assert_parity(observations, traces)
    assert initial == {"brief": {"k": 1}, "assumptions": ["base"]}
    assert observations[ENGINES[0]]["final"]["brief"] == {"k": 1}


@pytest.mark.parametrize(
    ("name", "partial", "options"),
    [
        ("unknown", {"bogus": 1}, {"allowed_keys": {"status", "items"}}),
        ("enum", {"status": "bogus"}, {"enums": {"status": ("running", "done")}}),
        ("limit", {"items": [1, 2, 3]}, {"limits": {"items": 2}}),
        ("reserved", {"events": ["hijack"]}, {}),
    ],
)
def test_partial_validation_parity(name, partial, options):
    def build(trace):
        def node(state):
            trace.append(name)
            return partial

        return GraphSpec(entry="node", nodes={"node": node}, edges={"node": END})

    observations, traces = run_scenario(build, init={"status": "running"}, **options)
    assert_parity(observations, traces)
    assert observations[ENGINES[0]]["error"] == "StateValidationError"


def test_initial_state_validation_parity():
    def build(trace):
        def node(state):
            trace.append("node")
            return {}

        return GraphSpec(entry="node", nodes={"node": node}, edges={"node": END})

    observations, traces = run_scenario(build, init={"unknown": 1}, allowed_keys={"known"})
    assert_parity(observations, traces)
    assert observations[ENGINES[0]]["error"] == "StateValidationError"


def test_router_unknown_target_parity():
    def build(trace):
        def node(state):
            trace.append("node")
            return {}

        return GraphSpec(
            entry="node",
            nodes={"node": node},
            conditional_edges={"node": lambda s: "ghost"},
        )

    observations, traces = run_scenario(build)
    assert_parity(observations, traces)
    assert observations[ENGINES[0]]["error"] == "GraphSpecError"


def test_reducer_parity():
    class Schema(TypedDict, total=False):
        log: Annotated[list, operator.add]
        count: int

    def build(trace):
        def node(state):
            trace.append("node")
            return {"log": ["x"], "count": state.get("count", 0) + 1}

        return GraphSpec(entry="node", nodes={"node": node}, edges={"node": END})

    observations, traces = run_scenario(
        build,
        init={"log": ["start"], "count": 0},
        reducers=extract_reducers(Schema),
        allowed_keys=Schema.__annotations__,
    )
    assert_parity(observations, traces)
    assert observations[ENGINES[0]]["final"]["log"] == ["start", "x"]


def test_events_tail_is_capped_in_both_engines():
    def build(trace):
        def bump(state):
            trace.append("bump")
            return {"n": state.get("n", 0) + 1}

        return GraphSpec(
            entry="bump",
            nodes={"bump": bump},
            conditional_edges={"bump": lambda s: "bump" if s.get("n", 0) < 8 else END},
        )

    observations, traces = run_scenario(build, init={"n": 0}, limits={"events": 3})
    assert_parity(observations, traces)
    assert observations[ENGINES[0]]["final"]["events"] == ["bump", "bump", "bump"]


def test_engine_resolution(monkeypatch):
    """LOOP_ENGINE：缺省自动、可强制、非法值与未安装都是明确错误。"""
    from loop_graph_core.graph import engine as engine_mod

    monkeypatch.setattr(engine_mod, "HAS_LANGGRAPH", False)
    assert engine_mod.resolve_engine({}) == "minigraph"
    assert engine_mod.resolve_engine({"LOOP_ENGINE": "minigraph"}) == "minigraph"
    with pytest.raises(RuntimeError, match="langgraph"):
        engine_mod.resolve_engine({"LOOP_ENGINE": "langgraph"})
    with pytest.raises(ValueError, match="LOOP_ENGINE"):
        engine_mod.resolve_engine({"LOOP_ENGINE": "nope"})

    monkeypatch.setattr(engine_mod, "HAS_LANGGRAPH", True)
    assert engine_mod.resolve_engine({}) == "langgraph"
    assert engine_mod.resolve_engine({"LOOP_ENGINE": "minigraph"}) == "minigraph"


def test_langgraph_missing_is_explicit(monkeypatch):
    """未安装 langgraph 时强制使用：明确报安装提示，不静默降级。"""
    from loop_graph_core.graph import langgraph_engine

    monkeypatch.setattr(langgraph_engine, "HAS_LANGGRAPH", False)
    spec = GraphSpec(entry="a", nodes={"a": lambda state: {}})
    with pytest.raises(RuntimeError, match="langgraph"):
        langgraph_engine.compile_langgraph(spec, max_steps=3)
