"""并行分支契约（#38）：`parallel_edges` 构造期校验 + BSP 超步执行语义。

语义规格见 docs/design/15-native-parallel-adr.md §2。这里以 minigraph（parity 的
语义基准）为主，LangGraph 未安装也能全绿；双引擎 parity 用例在
tests/test_engine_parity.py。
"""

from __future__ import annotations

import operator

import pytest

from loop_graph_core.graph import (
    END,
    GraphSpec,
    GraphSpecError,
    RecursionLimitError,
    StateValidationError,
    compile_graph,
    run_graph,
)
from loop_graph_core.session import RecoverRefusedError, _replay_target


def noop(state):
    return {}


def _run(spec, state=None, **kwargs):
    kwargs.setdefault("max_steps", 20)
    return run_graph(spec, state or {}, **kwargs)


def _recorder(calls):
    """返回 `node(name, payload=None)`：执行时记录调用并写出 payload。"""

    def node(name, payload=None):
        def run(state):
            calls.append(name)
            return dict(payload or {})

        return run

    return node


def _diamond(calls, *, parallel=("b", "c")):
    node = _recorder(calls)
    return GraphSpec(
        entry="a",
        nodes={
            "a": node("a"),
            "b": node("b", {"b": 1}),
            "c": node("c", {"c": 2}),
            "d": node("d"),
        },
        parallel_edges={"a": parallel},
        edges={"b": "d", "c": "d", "d": END},
    )


# --- 构造期校验 ----------------------------------------------------------------


def test_parallel_source_must_be_known():
    with pytest.raises(GraphSpecError, match="并行边源节点不存在"):
        GraphSpec(entry="a", nodes={"a": noop}, parallel_edges={"ghost": ("a",)})


def test_parallel_target_must_be_known():
    with pytest.raises(GraphSpecError, match="并行边指向未知节点"):
        GraphSpec(entry="a", nodes={"a": noop}, parallel_edges={"a": ("ghost",)})


def test_parallel_target_cannot_be_end():
    with pytest.raises(GraphSpecError, match="END"):
        GraphSpec(entry="a", nodes={"a": noop}, parallel_edges={"a": (END,)})


def test_parallel_source_cannot_mix_with_static_edge():
    with pytest.raises(GraphSpecError, match="静态边与并行边"):
        GraphSpec(
            entry="a",
            nodes={"a": noop, "b": noop},
            edges={"a": "b"},
            parallel_edges={"a": ("b",)},
        )


def test_parallel_source_cannot_mix_with_conditional_edge():
    with pytest.raises(GraphSpecError, match="条件边与并行边"):
        GraphSpec(
            entry="a",
            nodes={"a": noop, "b": noop},
            conditional_edges={"a": lambda s: "b"},
            parallel_edges={"a": ("b",)},
        )


def test_parallel_targets_must_be_unique():
    with pytest.raises(GraphSpecError, match="并行边目标重复"):
        GraphSpec(entry="a", nodes={"a": noop, "b": noop}, parallel_edges={"a": ("b", "b")})


def test_parallel_targets_must_be_tuple():
    """字符串 / 列表 / 生成器会被逐元素静默拆图，只接受元组（#46 O4）。"""
    for bad in ("b", ["b"], iter(["b"])):
        with pytest.raises(GraphSpecError, match="并行边目标必须是元组"):
            GraphSpec(entry="a", nodes={"a": noop, "b": noop}, parallel_edges={"a": bad})


# --- BSP 超步语义 --------------------------------------------------------------


def test_diamond_fan_out_fan_in_runs_join_once():
    calls: list[str] = []
    result = _run(_diamond(calls))
    assert calls == ["a", "b", "c", "d"]  # d 在同一超步被两条分支指向也只跑一次
    assert result["events"] == ["a", "b", "c", "d"]
    assert result["phase"] == "d"
    assert result["b"] == 1 and result["c"] == 2


def test_parallel_batch_executes_in_name_order():
    calls: list[str] = []
    result = _run(_diamond(calls, parallel=("c", "b")))  # 声明序故意反着写
    assert calls == ["a", "b", "c", "d"]
    assert result["events"] == ["a", "b", "c", "d"]


def test_join_reads_merged_branch_writes():
    seen: dict = {}
    calls: list[str] = []
    node = _recorder(calls)

    def join(state):
        seen.update(state)
        return {}

    spec = GraphSpec(
        entry="a",
        nodes={"a": node("a"), "b": node("b", {"b": 1}), "c": node("c", {"c": 2}), "d": join},
        parallel_edges={"a": ("b", "c")},
        edges={"b": "d", "c": "d", "d": END},
    )
    _run(spec)
    assert seen["b"] == 1 and seen["c"] == 2


def test_parallel_branches_read_same_snapshot():
    seen: list[tuple[str, object]] = []

    def b(state):
        seen.append(("b", state.get("c")))
        return {"b": 1}

    def c(state):
        seen.append(("c", state.get("b")))
        return {"c": 1}

    spec = GraphSpec(
        entry="a",
        nodes={"a": noop, "b": b, "c": c},
        parallel_edges={"a": ("b", "c")},
        edges={"b": END, "c": END},
    )
    _run(spec)
    assert sorted(seen) == [("b", None), ("c", None)]  # 彼此看不到同一超步的写入


def test_phase_inside_branch_is_own_name():
    seen: dict[str, object] = {}

    def b(state):
        seen["b"] = state["phase"]
        return {}

    def c(state):
        seen["c"] = state["phase"]
        return {}

    spec = GraphSpec(
        entry="a",
        nodes={"a": noop, "b": b, "c": c},
        parallel_edges={"a": ("b", "c")},
        edges={"b": END, "c": END},
    )
    _run(spec)
    assert seen == {"b": "b", "c": "c"}


def test_unequal_branch_lengths_retrigger_join():
    calls: list[str] = []
    node = _recorder(calls)
    spec = GraphSpec(
        entry="a",
        nodes={name: node(name) for name in "abcde"},
        parallel_edges={"a": ("b", "c")},
        edges={"b": "d", "c": "e", "e": "d", "d": END},
    )
    result = _run(spec)
    # 第 2 超步：b、c；第 3 超步：d（b 的后继）、e（c 的后继）同批；第 4 超步：d 再次被 e 触发。
    assert calls == ["a", "b", "c", "d", "e", "d"]
    assert result["events"] == ["a", "b", "c", "d", "e", "d"]


def test_branch_ending_does_not_stop_siblings():
    calls: list[str] = []
    node = _recorder(calls)
    spec = GraphSpec(
        entry="a",
        nodes={name: node(name) for name in "abcd"},
        parallel_edges={"a": ("b", "c")},
        edges={"b": END, "c": "d", "d": END},
    )
    result = _run(spec)
    assert calls == ["a", "b", "c", "d"]
    assert result["phase"] == "d"


def test_empty_parallel_targets_end():
    result = _run(GraphSpec(entry="a", nodes={"a": noop}, parallel_edges={"a": ()}))
    assert result["events"] == ["a"]


def test_conditional_edge_on_fan_out_target_is_rejected():
    """并行可达节点不得有条件边（#46 M1）：并行超步里路由输入不完整，两引擎无法一致。"""
    with pytest.raises(GraphSpecError, match="并行可达节点不得有条件边"):
        GraphSpec(
            entry="a",
            nodes={"a": noop, "b": noop, "c": lambda s: {"flag": True}, "d": noop},
            parallel_edges={"a": ("b", "c")},
            conditional_edges={"b": lambda s: "d" if s.get("flag") else END},
            edges={"c": END, "d": END},
        )


def test_conditional_edge_downstream_of_fan_out_is_rejected():
    """从 fan-out 目标可达的节点同样拒绝（不只直接目标）。"""
    with pytest.raises(GraphSpecError, match="并行可达节点不得有条件边"):
        GraphSpec(
            entry="a",
            nodes={"a": noop, "b": noop, "c": noop, "d": noop, "e": noop},
            parallel_edges={"a": ("b", "c")},
            conditional_edges={"d": lambda s: "e"},
            edges={"b": "d", "c": "d", "e": END},
        )


def test_conditional_edge_reachable_via_cycle_is_rejected():
    """环路把条件边源带回并行超步：同样拒绝。"""
    with pytest.raises(GraphSpecError, match="并行可达节点不得有条件边"):
        GraphSpec(
            entry="entry",
            nodes={"entry": noop, "a": noop, "b": noop, "c": noop},
            conditional_edges={"entry": lambda s: "a"},
            parallel_edges={"a": ("b", "c")},
            edges={"b": END, "c": "entry"},
        )


def test_conditional_edge_before_fan_out_is_allowed():
    """fan-out 之前的路由不受限制（路由在单节点超步里看到完整 state）。"""
    spec = GraphSpec(
        entry="entry",
        nodes={"entry": noop, "a": noop, "b": noop, "c": noop},
        conditional_edges={"entry": lambda s: "a"},
        parallel_edges={"a": ("b", "c")},
        edges={"b": END, "c": END},
    )
    assert _run(spec)["events"] == ["entry", "a", "b", "c"]


def test_events_records_branches_without_partial():
    calls: list[str] = []
    node = _recorder(calls)
    spec = GraphSpec(
        entry="a",
        nodes={"a": node("a"), "b": lambda s: None, "c": node("c")},
        parallel_edges={"a": ("b", "c")},
        edges={"b": END, "c": END},
    )
    assert _run(spec)["events"] == ["a", "b", "c"]


# --- 同键写入与 reducer --------------------------------------------------------


def test_parallel_same_key_reducer_applies_in_name_order():
    def write(name):
        return lambda state: {"log": [name]}

    spec = GraphSpec(
        entry="a",
        nodes={"a": noop, "m": write("m"), "n": write("n")},
        parallel_edges={"a": ("n", "m")},  # 声明序不影响合并序
        edges={"m": END, "n": END},
    )
    result = _run(spec, {"log": []}, reducers={"log": operator.add})
    assert result["log"] == ["m", "n"]


def test_parallel_same_key_non_commutative_reducer_follows_name_order():
    def write(name):
        return lambda state: {"x": name}

    spec = GraphSpec(
        entry="a",
        nodes={"a": noop, "m": write("m"), "n": write("n"), "o": write("o")},
        parallel_edges={"a": ("o", "n", "m")},
        edges={"m": END, "n": END, "o": END},
    )
    result = _run(spec, {"x": "base"}, reducers={"x": lambda old, new: f"{old}>{new}"})
    assert result["x"] == "base>m>n>o"  # 只保证按名序确定，不保证交换律


def test_parallel_same_key_without_reducer_is_rejected():
    spec = GraphSpec(
        entry="a",
        nodes={"a": noop, "m": lambda s: {"k": 1}, "n": lambda s: {"k": 2}},
        parallel_edges={"a": ("m", "n")},
        edges={"m": END, "n": END},
    )
    with pytest.raises(StateValidationError, match="并行写同键") as info:
        _run(spec, {"seed": 0})
    # 错误现场是「本超步之前」的 state：上一超步的记账在，本超步的写入不在。
    assert info.value.state["seed"] == 0
    assert "k" not in info.value.state
    assert info.value.state["phase"] == "a"
    assert info.value.state["events"] == ["a"]


def test_sequential_same_key_without_reducer_is_allowed():
    spec = GraphSpec(
        entry="a",
        nodes={"a": lambda s: {"k": 1}, "b": lambda s: {"k": 2}},
        edges={"a": "b", "b": END},
    )
    assert _run(spec)["k"] == 2  # 不同超步是普通覆盖，不是歧义写


# --- 预算与校验 ----------------------------------------------------------------


def test_superstep_counts_as_one_step():
    calls: list[str] = []
    with pytest.raises(RecursionLimitError) as info:
        _run(_diamond(calls), max_steps=2)
    assert str(info.value) == "recursion_limit"
    assert info.value.state["events"] == ["a", "b", "c"]
    assert info.value.state["phase"] == "c"  # 超步内最后执行的节点
    assert "frontier" not in info.value.state  # 递归超限不是可重放的超步失败


def test_failed_parallel_batch_is_atomic():
    """半超步失败：已成功分支的写入也不落 state（整批原子），现场是超步开始前。"""
    calls: list[str] = []

    def ok(state):
        calls.append("ok")
        return {"ok": True}

    def boom(state):
        calls.append("boom")
        raise RuntimeError("boom: branch failed")

    # 名序 ok < zfail：ok 先成功，zfail 后失败，成功分支的写入仍必须被整批丢弃。
    spec = GraphSpec(
        entry="a",
        nodes={"a": noop, "ok": ok, "zfail": boom},
        parallel_edges={"a": ("ok", "zfail")},
        edges={"ok": END, "zfail": END},
    )
    with pytest.raises(RuntimeError, match="boom: branch failed") as info:
        _run(spec, {"seed": 0})
    state = info.value.state
    assert "ok" not in state  # 成功兄弟节点的写入被整批丢弃
    assert state["seed"] == 0
    assert state["phase"] == "zfail"  # phase = 失败节点
    assert state["events"] == ["a"]  # events 停在失败超步之前
    assert state["frontier"] == ["ok", "zfail"]  # 失败超步的名单（recover 重放入口）
    assert calls == ["ok", "boom"]


def test_parallel_branches_fit_in_one_step():
    calls: list[str] = []
    result = _run(_diamond(calls), max_steps=3)  # 3 个超步，尽管节点执行了 4 次
    assert result["events"] == ["a", "b", "c", "d"]


def test_events_tail_caps_parallel_batches():
    calls: list[str] = []
    result = _run(_diamond(calls), limits={"events": 2})
    # [a] → [a,b,c] 截到 [b,c] → 追加 d 截到 [c,d]
    assert result["events"] == ["c", "d"]


def test_events_tail_zero_keeps_no_events():
    """`limits={"events": 0}` = 不保留事件（不是 `events[-0:]` 的全部保留）。"""
    calls: list[str] = []
    result = _run(_diamond(calls), limits={"events": 0})
    assert result["events"] == []
    assert result["phase"] == "d"  # phase 不受 events 上限影响


def test_merged_state_is_validated_after_reducer_accumulation():
    def append(state):
        return {"items": ["x"]}

    spec = GraphSpec(
        entry="append",
        nodes={"append": append},
        conditional_edges={"append": lambda s: "append" if len(s.get("items", ())) < 3 else END},
    )
    with pytest.raises(StateValidationError, match="超上限") as info:
        _run(spec, {"items": []}, limits={"items": 2}, reducers={"items": operator.add})
    assert info.value.state["items"] == ["x", "x"]  # 失败在合并后校验，现场是上一超步


# --- recover 重放入口（审计 C01）------------------------------------------------


def _twin_source_spec() -> GraphSpec:
    """两个 fan-out 源拥有相同目标集合：z 是实际执行的那个，a 从未执行。"""

    def b(state):
        raise RuntimeError("boom: b")

    return GraphSpec(
        entry="z",
        nodes={"z": noop, "a": noop, "x": noop, "b": b},
        parallel_edges={"z": ("x", "b"), "a": ("x", "b")},
        edges={"x": END, "b": END},
    )


def test_replay_source_uses_recorded_execution_position():
    """C01：恢复源必须是真实执行的 z，而不是目标集合相同的 a。"""
    with pytest.raises(RuntimeError, match="boom: b") as info:
        _run(_twin_source_spec())
    state = info.value.state
    assert state["frontier"] == ["b", "x"]
    assert state["frontier_source"] == ["z"]
    assert _replay_target(_twin_source_spec(), state["frontier"], state["frontier_source"]) == "z"


def test_old_checkpoint_ambiguous_replay_is_refused():
    """旧检查点没有 frontier_source：全图反查歧义 → 拒绝，不猜。"""
    with pytest.raises(RecoverRefusedError, match="无法唯一确定"):
        _replay_target(_twin_source_spec(), ["b", "x"], None)


def test_old_checkpoint_unique_replay_is_allowed():
    """旧检查点反查唯一时仍允许自动恢复。"""
    spec = GraphSpec(
        entry="fan",
        nodes={"fan": noop, "left": noop, "right": noop},
        parallel_edges={"fan": ("left", "right")},
        edges={"left": END, "right": END},
    )
    assert _replay_target(spec, ["left", "right"], None) == "fan"


def test_replay_source_nested_parallel():
    """嵌套并行：失败超步 {u, v} 的来源是 {q, r}，只有 q 是重放源。"""

    def v(state):
        raise RuntimeError("boom: v")

    spec = GraphSpec(
        entry="p",
        nodes={"p": noop, "q": noop, "r": noop, "u": noop, "v": v},
        parallel_edges={"p": ("q", "r"), "q": ("u", "v")},
        edges={"r": END, "u": END, "v": END},
    )
    with pytest.raises(RuntimeError, match="boom: v") as info:
        _run(spec)
    state = info.value.state
    assert state["frontier"] == ["u", "v"]
    assert state["frontier_source"] == ["q", "r"]
    assert _replay_target(spec, state["frontier"], state["frontier_source"]) == "q"


def test_engine_owned_keys_are_not_validated_at_entry():
    """G01：入口校验与超步后校验同口径，引擎键不参与 allowed_keys。"""
    calls: list[str] = []
    node = _recorder(calls)
    spec = GraphSpec(entry="a", nodes={"a": node("a")}, edges={"a": END})
    result = _run(spec, {"x": 0, "phase": "a", "events": ["a"]}, allowed_keys={"x"})
    assert result["x"] == 0
    assert result["events"] == ["a", "a"]
    assert result["phase"] == "a"


def test_unknown_business_key_is_still_rejected_at_entry():
    with pytest.raises(StateValidationError, match="未知 state 键"):
        _run(GraphSpec(entry="a", nodes={"a": noop}), {"x": 0, "bogus": 1}, allowed_keys={"x"})


def test_compile_graph_runs_parallel_branches():
    calls: list[str] = []
    compiled = compile_graph(_diamond(calls), max_steps=10, engine="minigraph")
    result = compiled.invoke({})
    assert result["events"] == ["a", "b", "c", "d"]
    assert calls == ["a", "b", "c", "d"]
