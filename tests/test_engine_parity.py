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
    StateValidationError,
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


def _skip_if_parity_unverified() -> None:
    """离线（未装 langgraph）时在断言之后显式 skip：让「没验 parity」在输出里可见。

    放在比较逻辑之后：minigraph 一侧的断言已经执行过，失败仍然是失败，只是标记
    「双引擎 parity 未验证」而不是静默通过（#46 O2）。
    """
    if len(ENGINES) == 1:
        pytest.skip("langgraph 未安装：parity 未验证（只跑了 minigraph 一侧）")


def assert_parity(observations, traces) -> None:
    _engines_agree(observations, traces)
    _skip_if_parity_unverified()


def _engines_agree(observations, traces) -> None:
    """严格比较两引擎的结果与 trace（不 skip：循环场景里可多次调用）。"""
    _observations_agree(observations)
    first = ENGINES[0]
    for engine in ENGINES[1:]:
        assert traces[engine] == traces[first], f"{engine} 与 {first} trace 不一致"


def _observations_agree(observations) -> None:
    """只比较可观测结果（终态 / 异常类型、文案、现场）。"""
    first = ENGINES[0]
    for engine in ENGINES[1:]:
        assert observations[engine] == observations[first], f"{engine} 与 {first} 结果不一致"


def assert_observations_parity(observations) -> None:
    """只比较可观测结果（终态 / 异常类型、文案、现场）：并行分支的 trace 顺序由线程调度决定。"""
    _observations_agree(observations)
    _skip_if_parity_unverified()


def assert_trace_multiset_parity(traces) -> None:
    """并行场景的 trace 只比较多重集合（LangGraph 并行任务在线程池里完成顺序不定）。"""
    first = ENGINES[0]
    for engine in ENGINES[1:]:
        assert sorted(traces[engine]) == sorted(traces[first]), f"{engine} 与 {first} trace 不一致"


@pytest.mark.required("langgraph")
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
    assert traces[ENGINES[0]] == ["a", "b", "c"]
    assert_parity(observations, traces)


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
        _engines_agree(observations, traces)
    _skip_if_parity_unverified()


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
    final = observations[ENGINES[0]]["final"]
    assert final["n"] == 3
    assert final["events"] == ["bump", "bump", "bump"]
    assert final["phase"] == "bump"
    assert_parity(observations, traces)


def test_recursion_limit_parity():
    def build(trace):
        def loop(state):
            trace.append("loop")
            return {"n": state.get("n", 0) + 1}

        return GraphSpec(entry="loop", nodes={"loop": loop}, edges={"loop": "loop"})

    observations, traces = run_scenario(build, init={"n": 0}, max_steps=5)
    first = observations[ENGINES[0]]
    assert first["error"] == "RecursionLimitError"
    assert first["message"] == "recursion_limit"
    assert first["state"]["n"] == 5
    assert len(first["state"]["events"]) == 5
    assert_parity(observations, traces)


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
    assert initial == {"brief": {"k": 1}, "assumptions": ["base"]}
    assert observations[ENGINES[0]]["final"]["brief"] == {"k": 1}
    assert_parity(observations, traces)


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
    assert observations[ENGINES[0]]["error"] == "StateValidationError"
    assert_parity(observations, traces)


def test_initial_state_validation_parity():
    def build(trace):
        def node(state):
            trace.append("node")
            return {}

        return GraphSpec(entry="node", nodes={"node": node}, edges={"node": END})

    observations, traces = run_scenario(build, init={"unknown": 1}, allowed_keys={"known"})
    assert observations[ENGINES[0]]["error"] == "StateValidationError"
    assert_parity(observations, traces)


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
    assert observations[ENGINES[0]]["error"] == "GraphSpecError"
    assert_parity(observations, traces)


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
    assert observations[ENGINES[0]]["final"]["log"] == ["start", "x"]
    assert_parity(observations, traces)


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
    assert observations[ENGINES[0]]["final"]["events"] == ["bump", "bump", "bump"]
    assert_parity(observations, traces)


# --- 并行分支 parity（#38，契约见 15-native-parallel-adr.md §2.3）----------------


@pytest.mark.required("langgraph")
def test_parallel_diamond_parity():
    """菱形 fan-out/fan-in：汇聚节点只跑一次，终态与 events 逐项一致。"""

    def build(trace):
        def node(name, payload=None):
            def run(state):
                trace.append(name)
                return dict(payload or {})

            return run

        return GraphSpec(
            entry="a",
            nodes={
                "a": node("a"),
                "b": node("b", {"b": 1}),
                "c": node("c", {"c": 2}),
                "d": node("d"),
            },
            parallel_edges={"a": ("b", "c")},
            edges={"b": "d", "c": "d", "d": END},
        )

    observations, traces = run_scenario(build)
    final = observations[ENGINES[0]]["final"]
    assert final["events"] == ["a", "b", "c", "d"]
    assert final["phase"] == "d"
    assert_trace_multiset_parity(traces)
    assert_observations_parity(observations)


def test_parallel_unequal_branches_parity():
    """分支长度不等：汇聚节点在不同超步被再次触发，events 顺序一致。"""

    def build(trace):
        def node(name):
            def run(state):
                trace.append(name)
                return {}

            return run

        return GraphSpec(
            entry="a",
            nodes={name: node(name) for name in "abcde"},
            parallel_edges={"a": ("b", "c")},
            edges={"b": "d", "c": "e", "e": "d", "d": END},
        )

    observations, traces = run_scenario(build)
    assert observations[ENGINES[0]]["final"]["events"] == ["a", "b", "c", "d", "e", "d"]
    assert_trace_multiset_parity(traces)
    assert_observations_parity(observations)


@pytest.mark.required("langgraph")
def test_parallel_same_key_reducer_parity():
    """并行写同键（有 reducer）：按节点名升序合并，两引擎结果一致。"""

    def build(trace):
        def write(name):
            def run(state):
                trace.append(name)
                return {"log": [name]}

            return run

        return GraphSpec(
            entry="a",
            nodes={"a": lambda s: {}, "m": write("m"), "n": write("n")},
            parallel_edges={"a": ("n", "m")},
            edges={"m": END, "n": END},
        )

    observations, traces = run_scenario(build, init={"log": []}, reducers={"log": operator.add})
    assert observations[ENGINES[0]]["final"]["log"] == ["m", "n"]
    assert_trace_multiset_parity(traces)
    assert_observations_parity(observations)


def test_parallel_same_key_without_reducer_parity():
    """并行写同键（无 reducer）：两引擎都拒绝，异常类型、文案与失败现场一致。"""

    def build(trace):
        def write(name, value):
            def run(state):
                trace.append(name)
                return {"k": value}

            return run

        return GraphSpec(
            entry="a",
            nodes={"a": lambda s: {}, "m": write("m", 1), "n": write("n", 2)},
            parallel_edges={"a": ("m", "n")},
            edges={"m": END, "n": END},
        )

    observations, traces = run_scenario(build)
    first = observations[ENGINES[0]]
    assert first["error"] == "StateValidationError"
    assert "并行写同键" in first["message"]
    assert first["state"]["phase"] == "a"
    assert first["state"]["events"] == ["a"]
    assert_trace_multiset_parity(traces)
    assert_observations_parity(observations)


def test_parallel_recursion_limit_parity():
    """自 fan-out 的环：每超步计 1 步，超限时两引擎的失败现场一致。"""

    def build(trace):
        def node(name):
            def run(state):
                trace.append(name)
                return {}

            return run

        return GraphSpec(
            entry="a",
            nodes={"a": node("a"), "b": node("b")},
            parallel_edges={"a": ("a", "b")},
            edges={"b": END},
        )

    observations, traces = run_scenario(build, max_steps=3)
    first = observations[ENGINES[0]]
    assert first["error"] == "RecursionLimitError"
    assert first["message"] == "recursion_limit"
    # 超步 1：[a]；超步 2、3：[a, b] 各一次。
    assert first["state"]["events"] == ["a", "a", "b", "a", "b"]
    assert first["state"]["phase"] == "b"
    assert_trace_multiset_parity(traces)
    assert_observations_parity(observations)


def test_parallel_branch_failure_parity():
    """并行超步内节点失败：异常类型、文案与失败现场（超步开始前 + phase=失败节点）一致。"""

    def build(trace):
        def node(name, payload=None, boom=False):
            def run(state):
                trace.append(name)
                if boom:
                    raise RuntimeError(f"boom: {name}")
                return dict(payload or {})

            return run

        return GraphSpec(
            entry="a",
            nodes={"a": node("a"), "b": node("b", {"b": 1}), "c": node("c", boom=True)},
            parallel_edges={"a": ("b", "c")},
            edges={"b": END, "c": END},
        )

    observations, traces = run_scenario(build)
    first = observations[ENGINES[0]]
    assert first["error"] == "RuntimeError"
    assert first["message"] == "boom: c"
    # b 的写入被整批丢弃；frontier = 失败超步的名单，frontier_source = 真实执行源。
    assert first["state"] == {
        "events": ["a"],
        "phase": "c",
        "frontier": ["b", "c"],
        "frontier_source": ["a"],
    }
    assert_trace_multiset_parity(traces)
    assert_observations_parity(observations)


def test_recursion_boundary_parity():
    """恰好用完预算且收敛 = 成功（两引擎同判；LangGraph 侧多给 1 步对齐它的 tick 检查）。"""

    def single(trace):
        def run(state):
            trace.append("a")
            return {}

        return GraphSpec(entry="a", nodes={"a": run}, edges={"a": END})

    def chain(trace):
        def node(name):
            def run(state):
                trace.append(name)
                return {}

            return run

        return GraphSpec(entry="a", nodes={"a": node("a"), "b": node("b")}, edges={"a": "b", "b": END})

    def diamond(trace):
        def node(name):
            def run(state):
                trace.append(name)
                return {}

            return run

        return GraphSpec(
            entry="a",
            nodes={name: node(name) for name in "abcd"},
            parallel_edges={"a": ("b", "c")},
            edges={"b": "d", "c": "d", "d": END},
        )

    for builder, limit, expected, parallel in (
        (single, 1, ["a"], False),
        (chain, 2, ["a", "b"], False),
        (diamond, 3, ["a", "b", "c", "d"], True),
    ):
        observations, traces = run_scenario(builder, max_steps=limit)
        assert observations[ENGINES[0]]["final"]["events"] == expected
        if parallel:
            _observations_agree(observations)
            assert_trace_multiset_parity(traces)
        else:
            _engines_agree(observations, traces)
    _skip_if_parity_unverified()


def test_recursion_budget_exhausted_parity():
    """预算不够时两引擎同判：exc.state 都停在恰好用完预算处（LangGraph 多跑的超步不算）。"""

    def build(trace):
        def node(name):
            def run(state):
                trace.append(name)
                return {"last": name}

            return run

        return GraphSpec(
            entry="a",
            nodes={name: node(name) for name in "abc"},
            edges={"a": "b", "b": "c", "c": END},
        )

    for limit in (1, 2):
        observations, traces = run_scenario(build, max_steps=limit)
        first = observations[ENGINES[0]]
        assert first["error"] == "RecursionLimitError"
        assert first["state"]["events"] == ["a", "b"][:limit]
        assert first["state"]["phase"] == ["a", "b"][limit - 1]
        _engines_agree(observations, traces)
    _skip_if_parity_unverified()


def test_ambiguous_parallel_write_before_recursion_parity():
    """票面 M3 复现：并行歧义写先于 recursion 判定，exc.state 不携带半超步写入。"""

    def build(trace):
        def writer(name, value):
            def run(state):
                trace.append(name)
                return {"k": value}

            return run

        return GraphSpec(
            entry="a",
            nodes={"a": writer("a", 1), "b": writer("b", 2)},
            parallel_edges={"a": ("a", "b")},
        )

    # 歧义写发生在预算内的第 2 个超步：两引擎都抛 StateValidationError。
    observations, traces = run_scenario(build, max_steps=2)
    first = observations[ENGINES[0]]
    assert first["error"] == "StateValidationError"
    assert first["state"] == {
        "k": 1,
        "events": ["a"],
        "phase": "a",
        "frontier": ["a", "b"],
        "frontier_source": ["a"],
    }
    _engines_agree(observations, traces)

    # 歧义写发生在「多给的」第 2 个超步（预算 1）：两引擎都判超限，现场 = 用完预算处。
    observations, traces = run_scenario(build, max_steps=1)
    first = observations[ENGINES[0]]
    assert first["error"] == "RecursionLimitError"
    assert first["state"] == {"k": 1, "events": ["a"], "phase": "a"}
    _engines_agree(observations, traces)
    _skip_if_parity_unverified()


def test_parallel_replay_source_parity():
    """审计 C01：两个 fan-out 源拥有相同目标集合时，两引擎都记录真实执行源 z。"""

    def build(trace):
        def node(name, boom=False):
            def run(state):
                trace.append(name)
                if boom:
                    raise RuntimeError(f"boom: {name}")
                return {}

            return run

        return GraphSpec(
            entry="z",
            nodes={"z": node("z"), "a": node("a"), "x": node("x"), "b": node("b", boom=True)},
            parallel_edges={"z": ("x", "b"), "a": ("x", "b")},
            edges={"x": END, "b": END},
        )

    observations, _traces = run_scenario(build)
    for engine in ENGINES:
        assert observations[engine]["state"]["frontier"] == ["b", "x"]
        assert observations[engine]["state"]["frontier_source"] == ["z"]  # 不是从未执行的 a
    # 不比较 trace：失败超步里 minigraph 顺序执行（b 先失败，x 不再跑），
    # LangGraph 并发执行（x 已跑完）；分支执行顺序本来就不在契约内（MIGRATION M10）。
    assert_observations_parity(observations)


def test_engine_owned_keys_at_entry_parity():
    """G01：带引擎键的入口 state 在 allowed_keys 下两引擎都可 invoke。"""

    def build(trace):
        def node(state):
            trace.append("node")
            return {"x": state.get("x", 0) + 1}

        return GraphSpec(entry="node", nodes={"node": node}, edges={"node": END})

    observations, traces = run_scenario(
        build, init={"x": 0, "phase": "seed", "events": ["seed"]}, allowed_keys={"x"}
    )
    first = observations[ENGINES[0]]
    assert first["final"]["x"] == 1
    assert first["final"]["events"] == ["seed", "node"]
    assert_parity(observations, traces)


def test_initial_validation_failure_state_is_current_not_stale():
    """同一 CompiledGraph 第二次 invoke 初始校验失败：exc.state 是本次入参，不是上一轮终态。"""
    for engine in ENGINES:
        spec = GraphSpec(entry="a", nodes={"a": lambda s: {"n": s.get("n", 0) + 1}}, edges={"a": END})
        compiled = compile_graph(spec, max_steps=5, engine=engine, allowed_keys={"n", "phase", "events"})
        assert compiled.invoke({"n": 0})["n"] == 1
        with pytest.raises(StateValidationError) as info:
            compiled.invoke({"n": 1, "bogus": True})
        assert info.value.state == {"n": 1, "bogus": True}


def test_reducer_error_mid_batch_state_is_pre_superstep():
    """同超步第二次写入时 reducer 抛错：exc.state 不含本批任何写入（原子性），两引擎一致。"""

    def bad_reducer(old, new):
        raise StateValidationError("bad reducer")

    def write(name):
        return lambda s: {"k": name}

    spec = GraphSpec(
        entry="a",
        nodes={"a": lambda s: {}, "m": write("m"), "n": write("n")},
        parallel_edges={"a": ("m", "n")},
        edges={"m": END, "n": END},
    )
    for engine in ENGINES:
        compiled = compile_graph(spec, max_steps=10, engine=engine, reducers={"k": bad_reducer})
        with pytest.raises(StateValidationError, match="bad reducer") as info:
            compiled.invoke({})
        state = info.value.state
        assert "k" not in state  # 半超步前缀不得泄漏进失败现场
        assert state == {
            "events": ["a"],
            "phase": "a",
            "frontier": ["m", "n"],
            "frontier_source": ["a"],
        }


def test_parallel_reducer_call_count_parity():
    """G07：同一批次只落定一次：reducer 调用次数与 minigraph 一致。"""
    counts: dict[str, int] = {}
    for engine in ENGINES:
        calls: list[int] = []

        def counting_add(old, new, _calls=calls):
            _calls.append(1)
            return old + new

        spec = GraphSpec(
            entry="a",
            nodes={"a": lambda s: {}, "m": lambda s: {"log": ["m"]}, "n": lambda s: {"log": ["n"]}},
            parallel_edges={"a": ("m", "n")},
            edges={"m": END, "n": END},
        )
        compiled = compile_graph(spec, max_steps=10, engine=engine, reducers={"log": counting_add})
        compiled.invoke({"log": []})
        counts[engine] = len(calls)
    first = ENGINES[0]
    for engine in ENGINES[1:]:
        assert counts[engine] == counts[first], counts
    assert counts[first] == 2  # 两次同键写各调用一次 reducer
    _skip_if_parity_unverified()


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
