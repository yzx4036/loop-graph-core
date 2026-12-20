"""agent 子命令：用本地 mock LLM 演示工具调用、预算、截断归档与异常继续。"""

from __future__ import annotations

import argparse
import copy
import json
from collections.abc import Callable
from typing import Any

from loop_graph_core.cli import emit_json, runtime_error
from loop_graph_core.graph import END, GraphSpec, compile_graph
from loop_graph_core.tool_loop import (
    Tool,
    ToolChoice,
    ToolLoopConfig,
    ToolLoopLimitError,
    ToolRegistry,
    tool_history_reducer,
    tool_loop_node,
)

from ..common import SubParsers


class _MockLLM:
    """按固定决策序列运行的 fake LLM，不访问网络或外部模型。"""

    def __init__(self, *, round_number: int = 1, expect_tool_error: bool = False) -> None:
        self._calls = 0
        self._round_number = round_number
        self._expect_tool_error = expect_tool_error

    def choose_tool(self, *, messages, tools) -> ToolChoice:
        """按轮次选择 echo / add；错误模式确认前序失败 observation 已回灌。"""
        del tools
        self._calls += 1
        index = (self._calls - 1) % 3
        if index == 0:
            return ToolChoice(
                tool="echo", arguments={"text": f"mock hello round {self._round_number}"}
            )
        if index == 1:
            if self._expect_tool_error:
                observation = next(
                    (
                        message
                        for message in reversed(messages)
                        if message.get("role") == "tool" and message.get("name") == "echo"
                    ),
                    None,
                )
                if observation is None or not observation.get("content", "").startswith("错误：ValueError"):
                    raise RuntimeError("mock LLM 未收到 echo 工具异常观察值")
            return ToolChoice(tool="add", arguments={"left": 19, "right": 23})
        return ToolChoice(content="工具结果已汇总：42")


def _registry(
    args: argparse.Namespace, archive_paths: list[str]
) -> tuple[ToolRegistry, Callable[[str, str], None] | None]:
    """注册 echo / add 两个工具；长结果走完整归档回调。"""
    registry = ToolRegistry()
    if args.long_result:
        echo_text = "LONG:" + "完整归档内容。" * 80
    else:
        echo_text = "mock hello"

    def echo(arguments: dict[str, Any]) -> str:
        if args.tool_error:
            raise ValueError("mock tool failure")
        return echo_text or str(arguments.get("text", ""))

    def add(arguments: dict[str, Any]) -> int:
        return int(arguments["left"]) + int(arguments["right"])

    registry.register(
        Tool(
            name="echo",
            description="返回输入文本",
            parameters={"type": "object", "properties": {"text": {"type": "string"}}},
            executor=echo,
        )
    )
    registry.register(
        Tool(
            name="add",
            description="计算两个整数之和",
            parameters={
                "type": "object",
                "properties": {"left": {"type": "integer"}, "right": {"type": "integer"}},
                "required": ["left", "right"],
            },
            executor=add,
        )
    )
    archive: Callable[[str, str], None] | None = None
    if args.long_result:
        archive_dir = args.home / "agent-archive"

        def archive(tool_name: str, full_text: str) -> None:
            archive_dir.mkdir(parents=True, exist_ok=True)
            path = archive_dir / f"{tool_name}-result.txt"
            path.write_text(full_text, encoding="utf-8")
            archive_paths.append(str(path))

    return registry, archive


def _run_once(args: argparse.Namespace, *, archive_paths: list[str]) -> dict[str, Any]:
    """编译带 tool_history reducer 的单节点图并执行一次工具循环。"""
    registry, archive = _registry(args, archive_paths)
    config = ToolLoopConfig(
        max_steps=2 if args.budget_exceeded else 8,
        result_limit=48,
        archive=archive,
    )
    node = tool_loop_node(
        registry,
        _MockLLM(expect_tool_error=args.tool_error),
        config=config,
    )
    graph = GraphSpec(entry="tools", nodes={"tools": node}, edges={"tools": END})
    compiled = compile_graph(
        graph,
        max_steps=8,
        engine=args.engine,
        reducers={"tool_history": tool_history_reducer},
    )
    return compiled.invoke({"tool_history": []})


def _cmd_run(args: argparse.Namespace) -> int:
    """运行固定工具调用剧本；预算超限按 CLI 错误契约返回退出码 1。"""
    archives: list[str] = []
    try:
        first = _run_once(args, archive_paths=archives)
        if not (args.budget_exceeded or args.long_result or args.tool_error):
            # 第二次 invoke 验证 GraphSpec reducer 对旧历史只追加、不覆盖。
            first_history = copy.deepcopy(first.get("tool_history", []))
            args.tool_error = False
            registry, archive = _registry(args, archives)
            node = tool_loop_node(
                registry,
                _MockLLM(round_number=2),
                config=ToolLoopConfig(result_limit=48, archive=archive),
            )
            graph = GraphSpec(entry="tools", nodes={"tools": node}, edges={"tools": END})
            second = compile_graph(
                graph,
                max_steps=8,
                engine=args.engine,
                reducers={"tool_history": tool_history_reducer},
            ).invoke({"tool_history": first.get("tool_history", [])})
            result = second
            prior_count = len(first_history)
            history = result.get("tool_history", [])
            appended_history = history[prior_count:]
            append_only = (
                history[:prior_count] == first_history
                and len(appended_history) == len(first_history)
                and appended_history != first_history
                and appended_history[0]["arguments"]["text"] == "mock hello round 2"
                and [record["tool"] for record in appended_history] == ["echo", "add"]
            )
        else:
            result = first
            prior_count = 0
            first_history = []
            appended_history = result.get("tool_history", [])
            append_only = True
    except ToolLoopLimitError as exc:
        return runtime_error(
            json.dumps(
                {
                    "error_type": "ToolLoopLimitError",
                    "error": str(exc),
                    "last_step": exc.records[-1].get("step") if exc.records else None,
                    "records": exc.records,
                },
                ensure_ascii=False,
            )
        )
    history = result.get("tool_history", [])
    emit_json(
        {
            "status": "ok",
            "history": history,
            "history_count": len(history),
            "prior_history_count": prior_count,
            "append_only": append_only,
            "prior_history": first_history,
            "appended_history": appended_history,
            "tool_error_observed": args.tool_error and not args.budget_exceeded,
            "final_answer": result.get("final_answer"),
            "archive_paths": archives,
        }
    )
    return 0


def register(subparsers: SubParsers) -> None:
    """注册 `agent run` 工具循环 demo 及其三个故障 / 边界模式。"""
    group = subparsers.add_parser("agent", help="工具调用循环：mock LLM / 预算 / 截断归档 / 异常继续")
    sub = group.add_subparsers(dest="agent_command", required=True)
    run = sub.add_parser("run", help="运行本地 mock LLM 工具调用循环")
    modes = run.add_mutually_exclusive_group()
    modes.add_argument("--budget-exceeded", action="store_true", help="工具调用步数超限")
    modes.add_argument("--long-result", action="store_true", help="工具长结果截断并完整归档")
    modes.add_argument("--tool-error", action="store_true", help="工具异常作为观察值后继续")
    run.set_defaults(func=_cmd_run, needs_home=True)
