"""工具调用循环（`tool_loop.py`）单测。

覆盖设计文档 09 B 节测试矩阵：scripted LLM 连续调 2 个工具后收敛、超步数明确失败、
工具异常继续、未知工具继续、截断 + 归档、时间预算（fake clock）、reducer 合并、
schema 列表；另加错误脱敏、非字符串结果序列化、自定义键名与 GraphSpec 集成。
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from loop_graph_core.clock import FixedClock
from loop_graph_core.graph import END, GraphSpec, merge_state, run_graph
from loop_graph_core.tool_loop import (
    ERROR_SUMMARY_LIMIT,
    TOOL_HISTORY_KEY,
    TOOL_NAME_LIMIT,
    Tool,
    ToolChoice,
    ToolLoopConfig,
    ToolLoopError,
    ToolLoopLimitError,
    ToolRegistry,
    UnknownToolError,
    tool_history_reducer,
    tool_loop_node,
)


class ScriptedLLM:
    """按脚本逐次返回决策的最小 LLM；记录每次收到的消息与工具描述。"""

    def __init__(self, choices: Sequence[ToolChoice]) -> None:
        self._choices = list(choices)
        self.calls: list[dict[str, Any]] = []

    def choose_tool(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> ToolChoice:
        self.calls.append(
            {"messages": [dict(m) for m in messages], "tools": [dict(t) for t in tools]}
        )
        if not self._choices:
            raise AssertionError("脚本已用尽：循环步数超过预期")
        return self._choices.pop(0)


class SteppingClock:
    """每次 now() 前进固定秒数的假时钟（带时区）。"""

    def __init__(self, step_seconds: float) -> None:
        self._instant = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self._step = timedelta(seconds=step_seconds)

    def now(self) -> datetime:
        current = self._instant
        self._instant += self._step
        return current


class ManualClock:
    """手动推进的假时钟：由测试或 LLM 决定时间怎么走。"""

    def __init__(self) -> None:
        self._instant = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self._instant

    def advance(self, seconds: float) -> None:
        self._instant += timedelta(seconds=seconds)


class AdvancingLLM:
    """在 choose_tool 内推进时钟的 LLM：模拟一次很慢的模型调用。"""

    def __init__(self, clock: ManualClock, seconds: float, choices: Sequence[ToolChoice]) -> None:
        self._clock = clock
        self._seconds = seconds
        self._choices = list(choices)
        self.calls = 0

    def choose_tool(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> ToolChoice:
        self.calls += 1
        self._clock.advance(self._seconds)
        return self._choices.pop(0)


def make_registry() -> ToolRegistry:
    """两个最小工具：add（算术）与 echo（原样返回 text）。"""
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="add",
            description="两数相加",
            parameters={
                "type": "object",
                "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
            },
            executor=lambda args: args["a"] + args["b"],
        )
    )
    registry.register(
        Tool(
            name="echo",
            description="原样返回 text",
            parameters={"type": "object", "properties": {"text": {"type": "string"}}},
            executor=lambda args: args["text"],
        )
    )
    return registry


# --- 注册表与 schema ----------------------------------------------------------


def test_schemas_list():
    schemas = make_registry().schemas()
    assert [s["name"] for s in schemas] == ["add", "echo"]  # 按名字排序，提示词稳定
    assert all(set(s) == {"name", "description", "parameters"} for s in schemas)
    assert schemas[0]["parameters"]["type"] == "object"
    assert schemas[0]["description"] == "两数相加"


def test_schemas_are_copies():
    registry = make_registry()
    registry.schemas()[0]["parameters"]["type"] = "篡改"
    assert registry.schemas()[0]["parameters"]["type"] == "object"


def test_registry_get_and_names():
    registry = make_registry()
    assert registry.get("echo") is not None
    assert registry.get("ghost") is None
    assert registry.names() == ("add", "echo")


def test_registry_rejects_duplicate_and_invalid():
    registry = make_registry()
    with pytest.raises(ValueError, match="已注册"):
        registry.register(registry.get("add"))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="非空"):
        registry.register(Tool(name="", description="", parameters={}, executor=lambda a: a))
    with pytest.raises(TypeError, match="Tool"):
        registry.register("不是工具")  # type: ignore[arg-type]


# --- 基本循环 -----------------------------------------------------------------


def test_two_tools_then_converge():
    llm = ScriptedLLM(
        [
            ToolChoice(tool="add", arguments={"a": 1, "b": 2}),
            ToolChoice(tool="echo", arguments={"text": "hi"}),
            ToolChoice(content="完成"),
        ]
    )
    node = tool_loop_node(make_registry(), llm)
    out = node({"messages": [{"role": "user", "content": "开始"}]})

    assert out == {
        TOOL_HISTORY_KEY: [
            {"step": 1, "tool": "add", "arguments": {"a": 1, "b": 2}, "result": "3", "error": None},
            {"step": 2, "tool": "echo", "arguments": {"text": "hi"}, "result": "hi", "error": None},
        ],
        "final_answer": "完成",
    }
    # 每次决策都拿到工具描述；第二次决策的消息里已有第一次的观察值。
    assert [t["name"] for t in llm.calls[0]["tools"]] == ["add", "echo"]
    assert llm.calls[1]["messages"][0] == {"role": "user", "content": "开始"}
    assert llm.calls[1]["messages"][-1]["role"] == "tool"
    assert llm.calls[1]["messages"][-1]["content"] == "3"


def test_converge_on_first_step_without_messages():
    llm = ScriptedLLM([ToolChoice(content="好的")])
    out = tool_loop_node(make_registry(), llm)({})
    assert out == {TOOL_HISTORY_KEY: [], "final_answer": "好的"}
    assert llm.calls[0]["messages"] == []


def test_converge_with_empty_content_gives_none():
    llm = ScriptedLLM([ToolChoice()])
    out = tool_loop_node(make_registry(), llm)({})
    assert out["final_answer"] is None


def test_messages_key_none_ignores_state_messages():
    llm = ScriptedLLM([ToolChoice(content="ok")])
    node = tool_loop_node(make_registry(), llm, messages_key=None)
    node({"messages": [{"role": "user", "content": "不应该被看到"}]})
    assert llm.calls[0]["messages"] == []


def test_custom_state_keys():
    llm = ScriptedLLM([ToolChoice(tool="echo", arguments={"text": "x"}), ToolChoice(content="y")])
    config = ToolLoopConfig(history_key="calls", final_key="answer")
    out = tool_loop_node(make_registry(), llm, config=config)({})
    assert set(out) == {"calls", "answer"}
    assert out["answer"] == "y"
    assert out["calls"][0]["result"] == "x"


def test_config_defaults():
    config = ToolLoopConfig()
    assert config.max_steps == 8
    assert config.max_seconds is None
    assert config.result_limit == 8192
    assert config.history_key == TOOL_HISTORY_KEY
    assert config.final_key == "final_answer"
    assert config.archive is None


def test_tool_choice_argument_dicts_are_isolated():
    first, second = ToolChoice(), ToolChoice()
    assert first.arguments == {}
    assert first.arguments is not second.arguments


# --- 错误路径 -----------------------------------------------------------------


def test_step_limit_fails_loudly():
    llm = ScriptedLLM([ToolChoice(tool="echo", arguments={"text": str(i)}) for i in range(5)])
    node = tool_loop_node(make_registry(), llm, config=ToolLoopConfig(max_steps=2))
    with pytest.raises(ToolLoopLimitError, match="max_steps=2") as info:
        node({})
    assert len(llm.calls) == 2  # 不会多问一次
    assert len(info.value.records) == 2
    message = str(info.value)
    assert "最后一步 #2 tool='echo'" in message
    assert "步数上限" in message


def test_converge_on_last_allowed_step_succeeds():
    llm = ScriptedLLM(
        [ToolChoice(tool="echo", arguments={"text": "x"}), ToolChoice(content="刚好")]
    )
    out = tool_loop_node(make_registry(), llm, config=ToolLoopConfig(max_steps=2))({})
    assert out["final_answer"] == "刚好"


def test_tool_exception_is_recorded_and_loop_continues():
    registry = ToolRegistry()

    def boom(args: Mapping[str, Any]) -> Any:
        raise RuntimeError("炸了")

    registry.register(Tool(name="boom", description="总是失败", parameters={}, executor=boom))
    llm = ScriptedLLM([ToolChoice(tool="boom"), ToolChoice(content="继续成功")])
    out = tool_loop_node(registry, llm)({})

    record = out[TOOL_HISTORY_KEY][0]
    assert record["tool"] == "boom"
    assert record["result"] == ""
    assert "RuntimeError" in record["error"]
    assert "炸了" not in record["error"]  # 外部异常原文默认不透传
    assert out["final_answer"] == "继续成功"
    assert llm.calls[1]["messages"][-1]["role"] == "tool"
    assert "错误" in llm.calls[1]["messages"][-1]["content"]


def test_unknown_tool_is_recorded_and_loop_continues():
    llm = ScriptedLLM([ToolChoice(tool="ghost"), ToolChoice(content="好了")])
    out = tool_loop_node(make_registry(), llm)({})

    record = out[TOOL_HISTORY_KEY][0]
    assert record["tool"] == "ghost"
    assert "未知工具" in record["error"]
    assert "add" in record["error"]  # 已注册工具可供排查
    assert out["final_answer"] == "好了"


def test_unknown_tool_error_message():
    message = str(UnknownToolError("ghost", ["add", "echo"]))
    assert "ghost" in message and "add" in message


SECRET = "sk-abcdefghijklmnopqrstuvwxyz123456"
ORDINARY = "普通敏感原文：客户手机号 13800001234"
LONG = "长" * 5000


def _assert_safe(text: str, *, limit: int) -> None:
    """摘要不含原始敏感内容（普通原文 / 凭据 / 超长文本）且长度受限。"""
    assert isinstance(text, str)
    assert SECRET not in text
    assert "13800001234" not in text
    assert "长" * 100 not in text
    assert len(text) <= limit


def test_executor_error_summary_is_safe_and_bounded():
    registry = ToolRegistry()

    def leaky(args: Mapping[str, Any]) -> Any:
        raise RuntimeError(f"{ORDINARY} api_key={SECRET} {LONG}")

    registry.register(Tool(name="leaky", description="泄露原文", parameters={}, executor=leaky))
    llm = ScriptedLLM([ToolChoice(tool="leaky"), ToolChoice(content="done")])
    out = tool_loop_node(registry, llm)({})

    error = out[TOOL_HISTORY_KEY][0]["error"]
    assert "RuntimeError" in error  # 排障所需的异常类别保留
    _assert_safe(error, limit=ERROR_SUMMARY_LIMIT + 32)
    # 下一轮工具消息同样干净。
    tool_message = llm.calls[1]["messages"][-1]
    assert tool_message["role"] == "tool"
    _assert_safe(tool_message["content"], limit=ERROR_SUMMARY_LIMIT + 64)


def test_archive_error_is_summarized_and_result_kept():
    def broken_archive(name: str, text: str) -> None:
        raise RuntimeError(f"归档失败 {ORDINARY} api_key={SECRET} {LONG}")

    llm = ScriptedLLM(
        [ToolChoice(tool="echo", arguments={"text": "x" * 50}), ToolChoice(content="done")]
    )
    config = ToolLoopConfig(result_limit=10, archive=broken_archive)
    out = tool_loop_node(make_registry(), llm, config=config)({})

    record = out[TOOL_HISTORY_KEY][0]
    assert "truncated 40 chars" in record["result"]  # 已成功的结果不因归档失败而丢
    assert "RuntimeError" in record["archive_error"]
    _assert_safe(record["archive_error"], limit=ERROR_SUMMARY_LIMIT + 32)
    assert out["final_answer"] == "done"


def test_unknown_tool_name_is_sanitized_and_bounded():
    bad_name = f"ghost api_key={SECRET} " + "x" * 200
    llm = ScriptedLLM([ToolChoice(tool=bad_name), ToolChoice(content="done")])
    out = tool_loop_node(make_registry(), llm)({})

    record = out[TOOL_HISTORY_KEY][0]
    _assert_safe(record["tool"], limit=TOOL_NAME_LIMIT + 1)
    _assert_safe(record["error"], limit=ERROR_SUMMARY_LIMIT + 64)
    # LLM 下一轮消息里的工具名与错误同样干净。
    _assert_safe(str(llm.calls[1]["messages"]), limit=2000)


def test_limit_error_text_is_sanitized_and_bounded():
    registry = ToolRegistry()

    def leaky(args: Mapping[str, Any]) -> Any:
        raise RuntimeError(f"{ORDINARY} api_key={SECRET} {LONG}")

    registry.register(Tool(name="leaky", description="", parameters={}, executor=leaky))
    llm = ScriptedLLM([ToolChoice(tool="leaky") for _ in range(3)])
    node = tool_loop_node(registry, llm, config=ToolLoopConfig(max_steps=1))
    with pytest.raises(ToolLoopLimitError) as info:
        node({})
    text = str(info.value)
    _assert_safe(text, limit=1000)
    assert "#1" in text and "max_steps=1" in text


#: 回调可以抛任意类型（含框架错误）：可信度按产生位置判断，而不是异常类型。
TOOL_LOOP_ERROR_FACTORIES = [
    pytest.param(lambda: ToolLoopError(f"PRIVATE_NOTE {ORDINARY}"), id="ToolLoopError"),
    pytest.param(lambda: ToolLoopLimitError(f"PRIVATE_NOTE {ORDINARY}"), id="ToolLoopLimitError"),
    pytest.param(
        lambda: UnknownToolError(f"PRIVATE_NOTE {ORDINARY}", ["add"]), id="UnknownToolError"
    ),
]


@pytest.mark.parametrize("make_exc", TOOL_LOOP_ERROR_FACTORIES)
def test_executor_tool_loop_error_text_is_not_trusted(make_exc):
    exc = make_exc()
    registry = ToolRegistry()

    def fail(args: Mapping[str, Any]) -> Any:
        raise exc

    registry.register(Tool(name="fail", description="抛框架异常", parameters={}, executor=fail))
    llm = ScriptedLLM([ToolChoice(tool="fail"), ToolChoice(content="done")])
    out = tool_loop_node(registry, llm)({})

    record = out[TOOL_HISTORY_KEY][0]
    assert type(exc).__name__ in record["error"]  # 类别名仍可排障
    assert "PRIVATE_NOTE" not in str(record)
    assert "PRIVATE_NOTE" not in str(llm.calls[1]["messages"])


def test_executor_tool_loop_error_absent_from_limit_error():
    registry = ToolRegistry()

    def fail(args: Mapping[str, Any]) -> Any:
        raise ToolLoopError(f"PRIVATE_NOTE {ORDINARY}")

    registry.register(Tool(name="fail", description="", parameters={}, executor=fail))
    llm = ScriptedLLM([ToolChoice(tool="fail")])
    with pytest.raises(ToolLoopLimitError) as info:
        tool_loop_node(registry, llm, config=ToolLoopConfig(max_steps=1))({})
    assert "PRIVATE_NOTE" not in str(info.value)
    assert "PRIVATE_NOTE" not in str(info.value.records)


@pytest.mark.parametrize("make_exc", TOOL_LOOP_ERROR_FACTORIES)
def test_archive_tool_loop_error_text_omitted_and_result_kept(make_exc):
    exc = make_exc()

    def broken_archive(name: str, text: str) -> None:
        raise exc

    llm = ScriptedLLM(
        [ToolChoice(tool="echo", arguments={"text": "x" * 50}), ToolChoice(content="done")]
    )
    config = ToolLoopConfig(result_limit=10, archive=broken_archive)
    out = tool_loop_node(make_registry(), llm, config=config)({})

    record = out[TOOL_HISTORY_KEY][0]
    assert "truncated 40 chars" in record["result"]  # 归档失败不丢已成功的结果
    assert type(exc).__name__ in record["archive_error"]
    assert "PRIVATE_NOTE" not in str(record)
    assert "PRIVATE_NOTE" not in str(llm.calls[1]["messages"])


# --- 结果截断与归档 -----------------------------------------------------------


def test_truncation_and_archive():
    archived: list[tuple[str, str]] = []
    full_text = "a" * 40 + "b" * 40 + "c" * 20  # 100 字符
    llm = ScriptedLLM(
        [ToolChoice(tool="echo", arguments={"text": full_text}), ToolChoice(content="done")]
    )
    config = ToolLoopConfig(result_limit=20, archive=lambda name, text: archived.append((name, text)))
    out = tool_loop_node(make_registry(), llm, config=config)({})

    result = out[TOOL_HISTORY_KEY][0]["result"]
    assert result == full_text[:15] + "…[truncated 80 chars]…" + full_text[-5:]
    assert len(full_text[:15]) + len(full_text[-5:]) == 20  # 头尾合计等于上限
    assert archived == [("echo", full_text)]  # 归档拿到完整原文


def test_exactly_at_limit_not_truncated_or_archived():
    archived: list[tuple[str, str]] = []
    text = "x" * 20
    llm = ScriptedLLM(
        [ToolChoice(tool="echo", arguments={"text": text}), ToolChoice(content="done")]
    )
    config = ToolLoopConfig(result_limit=20, archive=lambda name, t: archived.append((name, t)))
    out = tool_loop_node(make_registry(), llm, config=config)({})
    assert out[TOOL_HISTORY_KEY][0]["result"] == text
    assert archived == []


def test_truncation_small_limit_edge():
    llm = ScriptedLLM(
        [ToolChoice(tool="echo", arguments={"text": "abc"}), ToolChoice(content="done")]
    )
    out = tool_loop_node(make_registry(), llm, config=ToolLoopConfig(result_limit=1))({})
    assert out[TOOL_HISTORY_KEY][0]["result"] == "…[truncated 2 chars]…c"


def test_non_string_results_are_json_serialized():
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="payload",
            description="结构化返回",
            parameters={},
            executor=lambda args: {"中文": [1, 2], "x": None},
        )
    )

    class Weird:
        def __str__(self) -> str:
            return "weird!"

    registry.register(
        Tool(name="weird", description="不可序列化", parameters={}, executor=lambda args: Weird())
    )
    llm = ScriptedLLM(
        [
            ToolChoice(tool="payload"),
            ToolChoice(tool="weird"),
            ToolChoice(content="done"),
        ]
    )
    records = tool_loop_node(registry, llm)({})[TOOL_HISTORY_KEY]
    assert records[0]["result"] == '{"中文": [1, 2], "x": null}'
    assert records[1]["result"] == '"weird!"'  # 不可序列化对象走 default=str


# --- 时间预算 -----------------------------------------------------------------


def test_time_budget_with_fake_clock():
    llm = ScriptedLLM([ToolChoice(tool="echo", arguments={"text": "x"}) for _ in range(5)])
    config = ToolLoopConfig(max_steps=10, max_seconds=1.0)
    node = tool_loop_node(make_registry(), llm, config=config, clock=SteppingClock(2.0))
    with pytest.raises(ToolLoopLimitError, match="max_seconds") as info:
        node({})
    assert "已耗时" in str(info.value)
    assert "时间预算" in str(info.value)
    assert llm.calls == []  # 第一次决策前就已超时


def test_time_budget_within_budget_continues():
    llm = ScriptedLLM(
        [ToolChoice(tool="echo", arguments={"text": "x"}), ToolChoice(content="done")]
    )
    config = ToolLoopConfig(max_steps=5, max_seconds=10.0)
    out = tool_loop_node(make_registry(), llm, config=config, clock=SteppingClock(0.5))({})
    assert out["final_answer"] == "done"


def test_fixed_clock_never_exceeds_budget():
    llm = ScriptedLLM(
        [ToolChoice(tool="echo", arguments={"text": "x"}), ToolChoice(content="done")]
    )
    config = ToolLoopConfig(max_steps=5, max_seconds=0.001)
    clock = FixedClock(datetime(2026, 1, 1, tzinfo=timezone.utc))
    out = tool_loop_node(make_registry(), llm, config=config, clock=clock)({})
    assert out["final_answer"] == "done"


def test_slow_llm_final_answer_still_hits_deadline():
    clock = ManualClock()
    llm = AdvancingLLM(clock, 2.0, [ToolChoice(content="迟到的终答")])
    node = tool_loop_node(
        make_registry(), llm, config=ToolLoopConfig(max_seconds=1.0), clock=clock
    )
    with pytest.raises(ToolLoopLimitError, match="max_seconds") as info:
        node({})
    assert llm.calls == 1
    assert "#1" in str(info.value)  # 准确报告当前决策步数


def test_slow_llm_tool_choice_never_executes_tool():
    executed: list[Mapping[str, Any]] = []
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="effect",
            description="有副作用",
            parameters={},
            executor=lambda args: executed.append(args),
        )
    )
    clock = ManualClock()
    llm = AdvancingLLM(clock, 2.0, [ToolChoice(tool="effect")])
    node = tool_loop_node(registry, llm, config=ToolLoopConfig(max_seconds=1.0), clock=clock)
    with pytest.raises(ToolLoopLimitError, match="max_seconds"):
        node({})
    assert executed == []  # 预算耗尽后不得执行有副作用的工具


def test_deadline_boundary_exactly_at_budget_passes():
    clock = ManualClock()
    llm = AdvancingLLM(clock, 2.0, [ToolChoice(content="刚好")])
    node = tool_loop_node(
        make_registry(), llm, config=ToolLoopConfig(max_seconds=2.0), clock=clock
    )
    assert node({})["final_answer"] == "刚好"


def test_deadline_boundary_just_over_budget_fails():
    clock = ManualClock()
    llm = AdvancingLLM(clock, 2.001, [ToolChoice(content="迟到")])
    node = tool_loop_node(
        make_registry(), llm, config=ToolLoopConfig(max_seconds=2.0), clock=clock
    )
    with pytest.raises(ToolLoopLimitError, match="max_seconds"):
        node({})


# --- 历史归并 -----------------------------------------------------------------


def test_history_reducer_is_append_only():
    old = [{"step": 1}]
    new = [{"step": 2}]
    assert tool_history_reducer(old, new) == [{"step": 1}, {"step": 2}]
    assert old == [{"step": 1}]  # 不修改入参
    assert tool_history_reducer(None, new) == new  # type: ignore[arg-type]
    assert tool_history_reducer(old, None) == old  # type: ignore[arg-type]


def test_history_reducer_with_merge_state():
    merged = merge_state(
        {"tool_history": [{"step": 0}]},
        {"tool_history": [{"step": 1}]},
        reducers={"tool_history": tool_history_reducer},
    )
    assert merged["tool_history"] == [{"step": 0}, {"step": 1}]


def test_node_runs_in_graph_with_reducer():
    llm = ScriptedLLM(
        [ToolChoice(tool="echo", arguments={"text": "hi"}), ToolChoice(content="done")]
    )
    node = tool_loop_node(make_registry(), llm)
    spec = GraphSpec(entry="agent", nodes={"agent": node}, edges={"agent": END})
    seed = {"step": 0, "tool": "seed", "arguments": {}, "result": "", "error": None}
    final = run_graph(
        spec,
        {"messages": [], "tool_history": [seed]},
        max_steps=5,
        reducers={"tool_history": tool_history_reducer},
    )
    assert [record["tool"] for record in final["tool_history"]] == ["seed", "echo"]
    assert final["final_answer"] == "done"


# --- 构造期校验 ---------------------------------------------------------------


def test_node_rejects_invalid_inputs():
    with pytest.raises(TypeError, match="ToolRegistry"):
        tool_loop_node("不是注册表", ScriptedLLM([]))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="choose_tool"):
        tool_loop_node(make_registry(), object())  # type: ignore[arg-type]


# --- 边界与 state 契约 ---------------------------------------------------------


def test_zero_steps_boundary():
    llm = ScriptedLLM([ToolChoice(content="不该被问到")])
    node = tool_loop_node(make_registry(), llm, config=ToolLoopConfig(max_steps=0))
    with pytest.raises(ToolLoopLimitError, match="max_steps=0") as info:
        node({})
    assert llm.calls == []  # 一次也不问 LLM
    assert info.value.records == []
    assert "#0" in str(info.value)


def test_messages_are_deep_copied_and_not_written_back():
    original = [{"role": "user", "content": "hi", "meta": {"tags": ["a"]}}]
    snapshot = copy.deepcopy(original)

    class MutatingLLM:
        def choose_tool(
            self,
            *,
            messages: Sequence[Mapping[str, Any]],
            tools: Sequence[Mapping[str, Any]],
        ) -> ToolChoice:
            messages[0]["meta"]["tags"].append("mutated")  # type: ignore[index]
            return ToolChoice(content="done")

    node = tool_loop_node(make_registry(), MutatingLLM())
    out = node({"messages": original})
    assert original == snapshot  # 初始消息深复制：LLM 的原地修改不影响 state
    assert set(out) == {TOOL_HISTORY_KEY, "final_answer"}  # partial 不含 messages
