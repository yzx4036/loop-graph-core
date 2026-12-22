"""per-task DAG（`graph/dag.py`）单测：解析 / 校验 / 构图 / 路由 / state 持久化 / 双引擎。

覆盖设计文档 09 A 节的 9 条校验与测试矩阵：环、未知类型、悬空边、重复、不可达、
required 缺失、条件路由无命中、双引擎一致、旧静态 GraphSpec 回归。
未安装 langgraph 时只跑 minigraph（与 test_engine_parity 同口径）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

import pytest
from skip_reasons import MISSING_LANGGRAPH

from loop_graph_core.graph import (
    DAG_SCHEMA_VERSION,
    END,
    HAS_LANGGRAPH,
    DagError,
    DagNode,
    DagRoutingError,
    DagSpec,
    GraphSpec,
    NodeRegistry,
    PredicateRegistry,
    build_graph,
    compile_graph,
    dag_from_state,
    dag_to_state,
    run_graph,
)

ENGINES = ["minigraph"] + (["langgraph"] if HAS_LANGGRAPH else [])
#: 双引擎一致性测试必须两个引擎都在场；单引擎环境显式 skip（`pytest -rs` 可见原因）。
requires_langgraph = pytest.mark.skipif(not HAS_LANGGRAPH, reason=MISSING_LANGGRAPH)


def make_spec(**overrides: Any) -> dict[str, Any]:
    """一张合法的基准 DAG：start → judge →（fix | report），fix/report 是终止节点。"""
    data: dict[str, Any] = {
        "schema_version": 1,
        "entry": "start",
        "nodes": [
            {"id": "start", "type": "echo"},
            {"id": "judge", "type": "echo"},
            {"id": "fix", "type": "echo"},
            {"id": "report", "type": "echo"},
        ],
        "edges": [["start", "judge"]],
        "transitions": [
            {"source": "judge", "target": "fix", "key": "verdict", "equals": "fix"},
            {"source": "judge", "target": "report", "key": "verdict", "one_of": ["ok", "done"]},
        ],
    }
    data.update(overrides)
    return data


def test_from_dict_rejects_unknown_top_level_key():
    """G13：拼写错误的顶层键（如 transiton）直接报错，不静默忽略。"""
    data = make_spec()
    data["transiton"] = []
    with pytest.raises(DagError, match="未知顶层键"):
        DagSpec.from_dict(data)


def test_from_dict_rejects_unknown_node_key():
    """G13：节点对象的未知键同样拒绝（如 `parms`）。"""
    data = make_spec(nodes=[{"id": "start", "type": "echo", "parms": {}}])
    with pytest.raises(DagError, match="未知键"):
        DagSpec.from_dict(data)


def echo_factory(node: DagNode):
    """记录「这个节点跑过」的最小节点工厂。"""

    def echo(state: Mapping[str, Any]) -> dict[str, Any]:
        return {f"{node.id}_ran": True}

    return echo


def make_registry() -> NodeRegistry:
    registry = NodeRegistry()
    registry.register("echo", echo_factory)
    return registry


# --- 解析与往返 ---------------------------------------------------------------


def test_roundtrip_through_json():
    dag = DagSpec.from_dict(make_spec())
    payload = json.loads(json.dumps(dag.to_dict()))
    assert DagSpec.from_dict(payload) == dag


def test_equals_none_roundtrip():
    data = make_spec(
        nodes=[
            {"id": "start", "type": "echo"},
            {"id": "judge", "type": "echo"},
            {"id": "report", "type": "echo"},
        ],
        transitions=[{"source": "judge", "target": "report", "key": "flag", "equals": None}],
    )
    dag = DagSpec.from_dict(data)
    assert DagSpec.from_dict(dag.to_dict()) == dag


def test_nodes_must_be_a_list():
    with pytest.raises(DagError, match="nodes"):
        DagSpec.from_dict(
            make_spec(nodes={"start": {"id": "start", "type": "echo"}})
        )


def test_schema_version_too_new():
    with pytest.raises(DagError, match="升级"):
        DagSpec.from_dict(make_spec(schema_version=2))


@pytest.mark.parametrize("version", ["1", True, 1.0, None, 0])
def test_schema_version_invalid(version: Any):
    with pytest.raises(DagError, match="schema_version"):
        DagSpec.from_dict(make_spec(schema_version=version))


@pytest.mark.parametrize("version", [1, DAG_SCHEMA_VERSION])
def test_schema_version_accepted_consistently(version: int):
    """JSON 与直接构造两个入口对合法版本一致通过。"""
    DagSpec.from_dict(make_spec(schema_version=version))
    direct = DagSpec(entry="a", nodes={"a": DagNode("a", "echo")}, schema_version=version)
    build_graph(direct, make_registry())


@pytest.mark.parametrize("version", [DAG_SCHEMA_VERSION + 1, True, 0, -1])
def test_schema_version_rejected_consistently(version: Any):
    """JSON 与直接构造两个入口对非法版本报同样的错（bool / 过新 / 非正）。"""
    with pytest.raises(DagError) as json_info:
        DagSpec.from_dict(make_spec(schema_version=version))
    direct = DagSpec(entry="a", nodes={"a": DagNode("a", "echo")}, schema_version=version)
    with pytest.raises(DagError) as direct_info:
        build_graph(direct, make_registry())
    assert str(json_info.value) == str(direct_info.value)


def test_future_schema_version_hints_upgrade():
    """直接构造的未来版本在构图期也提示「请升级框架」。"""
    direct = DagSpec(
        entry="a", nodes={"a": DagNode("a", "echo")}, schema_version=DAG_SCHEMA_VERSION + 1
    )
    with pytest.raises(DagError, match="升级"):
        build_graph(direct, make_registry())


# --- 9 条校验 ----------------------------------------------------------------


def test_entry_must_exist():
    with pytest.raises(DagError, match="entry"):
        DagSpec.from_dict(make_spec(entry="ghost"))


def test_duplicate_node_id():
    data = make_spec(
        entry="a",
        nodes=[{"id": "a", "type": "echo"}, {"id": "a", "type": "echo"}],
        edges=[],
        transitions=[],
    )
    with pytest.raises(DagError, match="重复节点"):
        DagSpec.from_dict(data)


def test_reserved_node_id_rejected():
    data = make_spec(nodes=[{"id": END, "type": "echo"}], entry=END, edges=[], transitions=[])
    with pytest.raises(DagError, match="保留哨兵"):
        DagSpec.from_dict(data)


def test_duplicate_edge():
    data = make_spec(edges=[["start", "judge"], ["start", "judge"]])
    with pytest.raises(DagError, match="重复边"):
        DagSpec.from_dict(data)


def test_self_loop_edge():
    data = make_spec(edges=[["start", "start"]], transitions=[])
    with pytest.raises(DagError, match="自环"):
        DagSpec.from_dict(data)


def test_dangling_edge():
    data = make_spec(edges=[["start", "ghost"]], transitions=[])
    with pytest.raises(DagError, match="未知节点"):
        DagSpec.from_dict(data)


def test_dangling_transition():
    data = make_spec(
        transitions=[{"source": "judge", "target": "ghost", "key": "k", "equals": 1}]
    )
    with pytest.raises(DagError, match="未知节点"):
        DagSpec.from_dict(data)


def test_cycle_across_edges_and_transitions():
    data = make_spec(
        edges=[["start", "judge"], ["fix", "judge"]],
        transitions=[{"source": "judge", "target": "fix", "key": "verdict", "equals": "fix"}],
    )
    with pytest.raises(DagError, match="无环"):
        DagSpec.from_dict(data)


def test_cycle_static_edges():
    data = make_spec(edges=[["start", "judge"], ["judge", "start"]], transitions=[])
    with pytest.raises(DagError, match="无环"):
        DagSpec.from_dict(data)


def test_unreachable_node():
    data = make_spec(
        nodes=[
            {"id": "start", "type": "echo"},
            {"id": "judge", "type": "echo"},
            {"id": "report", "type": "echo"},
            {"id": "orphan", "type": "echo"},
        ],
        edges=[["start", "judge"]],
        transitions=[{"source": "judge", "target": "report", "key": "v", "equals": "ok"}],
    )
    with pytest.raises(DagError, match="不可达"):
        DagSpec.from_dict(data)


def test_same_source_static_and_transition():
    data = make_spec(
        edges=[["start", "judge"], ["judge", "report"]],
        transitions=[{"source": "judge", "target": "fix", "key": "v", "equals": "fix"}],
    )
    with pytest.raises(DagError, match="不得同时"):
        DagSpec.from_dict(data)


def _matcher_spec(transition: dict[str, Any]) -> dict[str, Any]:
    """除被测转移外完全合法的夹具：fix / report 都可达、无环。

    第一条合法转移保证替换 transitions 不会顺带制造「不可达节点」，
    这样失败只能来自匹配器规则本身。
    """
    return make_spec(
        transitions=[
            {"source": "judge", "target": "fix", "key": "v", "equals": "fix"},
            transition,
        ]
    )


def test_matcher_fixture_is_otherwise_valid():
    """夹具自证：把非法转移换成合法转移后，同一夹具能解析通过。"""
    dag = DagSpec.from_dict(
        _matcher_spec({"source": "judge", "target": "report", "key": "v", "equals": "ok"})
    )
    assert len(dag.transitions) == 2


@pytest.mark.parametrize(
    ("transition", "reason"),
    [
        (
            {"source": "judge", "target": "report", "key": "k", "equals": 1, "one_of": [1]},
            "恰好给",
        ),
        ({"source": "judge", "target": "report", "key": "k"}, "恰好给"),
        (
            {"source": "judge", "target": "report", "key": "k", "one_of": []},
            "one_of 不能为空",
        ),
        (
            {"source": "judge", "target": "report", "key": "k", "when": "p"},
            "when 转移不需要 key",
        ),
    ],
)
def test_transition_needs_exactly_one_matcher(transition: dict[str, Any], reason: str):
    with pytest.raises(DagError, match=reason):
        DagSpec.from_dict(_matcher_spec(transition))


@pytest.mark.parametrize("when", ["", 3, None])
def test_when_must_be_a_non_empty_name(when: Any):
    data = _matcher_spec({"source": "judge", "target": "report", "when": when})
    with pytest.raises(DagError, match="when 必须是非空字符串"):
        DagSpec.from_dict(data)


# --- registry 与构图 ---------------------------------------------------------


def test_registry_types_resolve_and_duplicate():
    registry = make_registry()
    assert registry.types() == ("echo",)
    assert registry.resolve("echo") is echo_factory
    with pytest.raises(DagError, match="已注册"):
        registry.register("echo", echo_factory)
    with pytest.raises(DagError, match="未知节点类型"):
        registry.resolve("ghost")


def test_unknown_node_type_lists_registered():
    dag = DagSpec.from_dict({"entry": "p", "nodes": [{"id": "p", "type": "ghost"}]})
    with pytest.raises(DagError) as info:
        build_graph(dag, make_registry())
    message = str(info.value)
    assert "ghost" in message and "echo" in message


def test_factory_gets_node_with_params():
    seen: list[DagNode] = []

    def probe(node: DagNode):
        seen.append(node)
        return lambda state: {}

    registry = NodeRegistry()
    registry.register("probe", probe)
    dag = DagSpec.from_dict(
        {"entry": "p", "nodes": [{"id": "p", "type": "probe", "params": {"x": 1}}]}
    )
    build_graph(dag, registry)
    assert seen == [DagNode(id="p", type="probe", params={"x": 1})]


def test_required_gate_missing():
    dag = DagSpec.from_dict(make_spec())
    with pytest.raises(DagError, match="门禁"):
        build_graph(dag, make_registry(), required=["audit"])


def test_required_gate_present():
    dag = DagSpec.from_dict(make_spec())
    graph = build_graph(dag, make_registry(), required=["judge"])
    assert "judge" in graph.nodes


def _branching_spec(*, bypass: bool) -> dict[str, Any]:
    """start 分流到 gate（gate → report）；bypass=True 时 start 也能直达 report。"""
    transitions: list[dict[str, Any]] = [
        {"source": "start", "target": "gate", "key": "route", "equals": "gate"},
    ]
    if bypass:
        transitions.append(
            {"source": "start", "target": "report", "key": "route", "equals": "report"}
        )
    return {
        "entry": "start",
        "nodes": [
            {"id": "start", "type": "echo"},
            {"id": "gate", "type": "echo"},
            {"id": "report", "type": "echo"},
        ],
        "edges": [["gate", "report"]],
        "transitions": transitions,
    }


def test_required_gate_must_dominate_all_terminals():
    """start 可绕过 gate 直达 report：required=['gate'] 在构图期拒绝。"""
    dag = DagSpec.from_dict(_branching_spec(bypass=True))
    build_graph(dag, make_registry())  # 图本身合法
    with pytest.raises(DagError, match="支配"):
        build_graph(dag, make_registry(), required=["gate"])


def test_required_gate_dominating_is_ok():
    """所有分支都经过 gate：required=['gate'] 正常构图。"""
    dag = DagSpec.from_dict(_branching_spec(bypass=False))
    graph = build_graph(dag, make_registry(), required=["gate"])
    assert "gate" in graph.nodes


def test_required_gate_must_be_reachable():
    """required 节点本身必须存在（存在即从 entry 可达，可达性由 _validate 保证）。"""
    dag = DagSpec.from_dict(_branching_spec(bypass=False))
    with pytest.raises(DagError, match="门禁"):
        build_graph(dag, make_registry(), required=["audit"])


def test_required_empty_skips_dominator_computation(monkeypatch: pytest.MonkeyPatch):
    """required 为空：不计算支配集合（O(V²) 开销只在声明门禁时付）。"""
    from loop_graph_core.graph import dag as dag_module

    original = dag_module._dominators
    calls: list[DagSpec] = []

    def counting(dag: DagSpec) -> dict[str, set[str]]:
        calls.append(dag)
        return original(dag)

    monkeypatch.setattr(dag_module, "_dominators", counting)

    build_graph(DagSpec.from_dict(make_spec()), make_registry())
    assert calls == []

    build_graph(DagSpec.from_dict(make_spec()), make_registry(), required=["judge"])
    assert len(calls) == 1


def test_terminal_nodes_get_end_edges():
    graph = build_graph(DagSpec.from_dict(make_spec()), make_registry())
    assert graph.edges["start"] == "judge"
    assert graph.edges["fix"] == END
    assert graph.edges["report"] == END
    assert set(graph.conditional_edges) == {"judge"}


def test_single_node_dag_is_just_end():
    dag = DagSpec.from_dict({"entry": "only", "nodes": [{"id": "only", "type": "echo"}]})
    graph = build_graph(dag, make_registry())
    assert graph.edges == {"only": END}


# --- 路由 --------------------------------------------------------------------


@pytest.mark.parametrize(("verdict", "expected"), [("fix", "fix"), ("ok", "report"), ("done", "report")])
def test_transition_routing(verdict: str, expected: str):
    graph = build_graph(DagSpec.from_dict(make_spec()), make_registry())
    final = run_graph(graph, {"verdict": verdict}, max_steps=10)
    assert final["phase"] == expected
    assert final["events"] == ["start", "judge", expected]


def test_first_matching_transition_wins():
    data = make_spec(
        transitions=[
            {"source": "judge", "target": "fix", "key": "verdict", "one_of": ["ok", "fix"]},
            {"source": "judge", "target": "report", "key": "verdict", "equals": "ok"},
        ]
    )
    graph = build_graph(DagSpec.from_dict(data), make_registry())
    final = run_graph(graph, {"verdict": "ok"}, max_steps=10)
    assert final["phase"] == "fix"


def test_router_no_match_reports_source_key_value():
    graph = build_graph(DagSpec.from_dict(make_spec()), make_registry())
    with pytest.raises(DagRoutingError) as info:
        run_graph(graph, {"verdict": "weird"}, max_steps=10)
    message = str(info.value)
    assert "judge" in message and "verdict" in message and "weird" in message


def test_router_no_match_does_not_dump_state():
    """路由失败只给安全摘要：容器给类型与长度，标量脱敏并限长，原始内容不出现。"""
    secret = "sk-live-" + "A1b2C3d4" * 5
    long_private = "内部长文本" * 200
    data = make_spec(
        nodes=[
            {"id": "start", "type": "echo"},
            {"id": "judge", "type": "echo"},
            {"id": "report", "type": "echo"},
        ],
        edges=[["start", "judge"]],
        transitions=[
            {"source": "judge", "target": "report", "key": "tool_history", "equals": "done"},
            {"source": "judge", "target": "report", "key": "api_key", "equals": "expected"},
            {"source": "judge", "target": "report", "key": "note", "equals": "x"},
        ],
    )
    graph = build_graph(DagSpec.from_dict(data), make_registry())
    state = {
        "tool_history": [{"token": secret, "result": long_private}],
        "api_key": secret,
        "note": long_private,
    }
    with pytest.raises(DagRoutingError) as info:
        run_graph(graph, state, max_steps=10)
    message = str(info.value)
    assert "judge" in message
    assert all(key in message for key in ("tool_history", "api_key", "note"))
    assert "<list len=1>" in message
    assert secret not in message
    assert long_private not in message
    assert len(message) < 1000


def test_equals_none_matches_only_explicit_none():
    data = make_spec(
        nodes=[
            {"id": "start", "type": "echo"},
            {"id": "judge", "type": "echo"},
            {"id": "report", "type": "echo"},
        ],
        transitions=[{"source": "judge", "target": "report", "key": "flag", "equals": None}],
    )
    graph = build_graph(DagSpec.from_dict(data), make_registry())
    assert run_graph(graph, {"flag": None}, max_steps=10)["phase"] == "report"
    with pytest.raises(DagRoutingError, match="<缺失>"):
        run_graph(graph, {}, max_steps=10)


# --- state 持久化 -------------------------------------------------------------


def test_dag_state_roundtrip():
    dag = DagSpec.from_dict(make_spec())
    state = dag_to_state(dag)
    assert set(state) == {"dag"}
    restored = dag_from_state(json.loads(json.dumps(state)))
    assert restored == dag


def test_dag_from_state_missing_key():
    with pytest.raises(DagError, match="dag"):
        dag_from_state({"thread_id": "x"})


# --- metadata 扩展点 ----------------------------------------------------------


def test_metadata_defaults_to_empty():
    assert DagSpec.from_dict(make_spec()).metadata == {}


def test_metadata_nested_roundtrip():
    metadata = {
        "tags": ["a", "b"],
        "limits": {"steps": 3, "nested": {"x": None, "on": True}},
        "owner": "downstream",
    }
    dag = DagSpec.from_dict(make_spec(metadata=metadata))
    assert dag.metadata == metadata
    payload = json.loads(json.dumps(dag.to_dict()))
    restored = DagSpec.from_dict(payload)
    assert restored == dag
    assert restored.metadata == metadata


def test_metadata_must_be_mapping():
    with pytest.raises(DagError, match="metadata"):
        DagSpec.from_dict(make_spec(metadata=["not", "a", "mapping"]))


def test_metadata_is_a_dict_copy():
    source = {"k": 1}
    dag = DagSpec.from_dict(make_spec(metadata=source))
    source["k"] = 2
    assert dag.metadata == {"k": 1}


# --- 命名判定函数扩展点 -------------------------------------------------------


def make_predicates() -> PredicateRegistry:
    registry = PredicateRegistry()

    def needs_fix(state: Mapping[str, Any]) -> bool:
        return len(state.get("items", ())) > 2

    registry.register("needs_fix", needs_fix)
    return registry


def predicate_spec() -> dict[str, Any]:
    return make_spec(
        transitions=[
            {"source": "judge", "target": "fix", "when": "needs_fix"},
            {"source": "judge", "target": "report", "key": "verdict", "one_of": ["ok", "done"]},
        ]
    )


def test_when_roundtrip():
    dag = DagSpec.from_dict(predicate_spec())
    assert dag.to_dict()["transitions"][0] == {
        "source": "judge",
        "target": "fix",
        "when": "needs_fix",
    }
    assert DagSpec.from_dict(dag.to_dict()) == dag


@pytest.mark.parametrize(("items", "expected"), [([1, 2, 3], "fix"), ([1], "report")])
def test_when_routing(items: list[int], expected: str):
    graph = build_graph(
        DagSpec.from_dict(predicate_spec()), make_registry(), predicates=make_predicates()
    )
    final = run_graph(graph, {"items": items, "verdict": "ok"}, max_steps=10)
    assert final["phase"] == expected


def test_when_requires_predicates_at_build_time():
    dag = DagSpec.from_dict(predicate_spec())
    with pytest.raises(DagError, match="predicates"):
        build_graph(dag, make_registry())


def test_when_unknown_predicate_lists_registered():
    dag = DagSpec.from_dict(predicate_spec())
    with pytest.raises(DagError) as info:
        build_graph(dag, make_registry(), predicates=PredicateRegistry())
    message = str(info.value)
    assert "未知判定函数" in message and "needs_fix" in message


def test_predicate_registry_ops():
    registry = make_predicates()
    assert registry.names() == ("needs_fix",)
    assert registry.resolve("needs_fix")({"items": [1, 2, 3]}) is True
    assert registry.resolve("needs_fix")({"items": []}) is False
    with pytest.raises(DagError, match="已注册"):
        registry.register("needs_fix", lambda state: True)
    with pytest.raises(DagError, match="未知判定函数"):
        registry.resolve("ghost")
    with pytest.raises(DagError, match="可调用"):
        registry.register("bad", None)  # type: ignore[arg-type]


def test_when_no_match_error_lists_predicate_and_values():
    graph = build_graph(
        DagSpec.from_dict(predicate_spec()), make_registry(), predicates=make_predicates()
    )
    with pytest.raises(DagRoutingError) as info:
        run_graph(graph, {"items": [1], "verdict": "weird"}, max_steps=10)
    message = str(info.value)
    assert "needs_fix" in message and "verdict" in message and "weird" in message


# --- 双引擎与旧图谱回归 -------------------------------------------------------


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("verdict", ["fix", "ok", "done"])
def test_dag_runs_on_engine(engine: str, verdict: str):
    """单引擎功能：每个可用引擎都能正确路由（无 langgraph 时只跑 minigraph）。"""
    graph = build_graph(DagSpec.from_dict(make_spec()), make_registry())
    final = compile_graph(graph, max_steps=10, engine=engine).invoke({"verdict": verdict})
    assert final["events"] == ["start", "judge", "fix" if verdict == "fix" else "report"]


@requires_langgraph
@pytest.mark.parametrize("verdict", ["fix", "ok", "done"])
def test_engine_parity(verdict: str):
    """双引擎一致性：minigraph 与 langgraph 的最终 state 逐字段相等。"""
    results: dict[str, dict[str, Any]] = {}
    for engine in ("minigraph", "langgraph"):
        graph = build_graph(DagSpec.from_dict(make_spec()), make_registry())
        compiled = compile_graph(graph, max_steps=10, engine=engine)
        results[engine] = compiled.invoke({"verdict": verdict})
    assert results["langgraph"] == results["minigraph"]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(("items", "expected"), [((), "report"), ((1, 2, 3), "fix")])
def test_predicate_routing_on_engine(engine: str, items: tuple[int, ...], expected: str):
    """单引擎功能：命名判定函数编译出的路由在每个可用引擎上都正确。"""
    graph = build_graph(
        DagSpec.from_dict(predicate_spec()), make_registry(), predicates=make_predicates()
    )
    final = compile_graph(graph, max_steps=10, engine=engine).invoke(
        {"items": list(items), "verdict": "ok"}
    )
    assert final["phase"] == expected


@requires_langgraph
@pytest.mark.parametrize("items", [(), (1, 2, 3)])
def test_engine_parity_with_predicate(items: tuple[int, ...]):
    """命名判定函数编译出的路由同样是双引擎一致的。"""
    results: dict[str, dict[str, Any]] = {}
    for engine in ("minigraph", "langgraph"):
        graph = build_graph(
            DagSpec.from_dict(predicate_spec()), make_registry(), predicates=make_predicates()
        )
        results[engine] = compile_graph(graph, max_steps=10, engine=engine).invoke(
            {"items": list(items), "verdict": "ok"}
        )
    assert results["langgraph"] == results["minigraph"]


def test_static_graphspec_regression():
    """旧静态 GraphSpec 行为不变：手写边照常执行。"""
    spec = GraphSpec(
        entry="a",
        nodes={"a": lambda state: {"n": state.get("n", 0) + 1}},
        edges={"a": END},
    )
    final = run_graph(spec, {"n": 0}, max_steps=3)
    assert final["n"] == 1
    assert final["events"] == ["a"]
