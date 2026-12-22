"""工具调用循环原语：LLM 驱动的工具选择（#9）。

把「LLM 决定调用哪个工具 → 执行 → 观察值回灌 → 再决定」的经典 agent 循环
封装成一个可复用的 `NodeFn`：

- `Tool` / `ToolRegistry`：工具元数据（JSON Schema）+ 执行器，注册表给 LLM
  提供工具描述（`schemas()`）；
- `ToolCallingLLM` 协议：`choose_tool(messages, tools) -> ToolChoice`，
  `tool is None` 表示收敛（终答）；
- `ToolLoopConfig`：步数 / 时间预算、单条结果上限、state 键名与归档回调；
- `tool_loop_node`：构造节点；返回 partial `{history_key: [...], final_key: ...}`；
- `tool_history_reducer`：append-only 归并，可注册进 `GraphSpec` 的 reducers。

失败口径：

- 工具执行器异常、未知工具 → 记一条带 `error` 的观察值并继续，不中断循环；
  执行器 / 归档回调的异常一律只留类别名（按产生位置判断，不透传原文），
  未知工具诊断脱敏限长，模型提供的工具名统一脱敏限长；
- 归档回调异常不丢弃已成功的结果：记录 `archive_error`，`result` 照常保留；
- 步数超 `max_steps` 或耗时超 `max_seconds` → `ToolLoopLimitError`，
  消息含最后一步与原因，异常上带已记录的观察值（`records`）；
- 历史 append-only：节点只返回本轮新增记录，由 reducer 合并进旧历史。

零运行时依赖：只用标准库；时间预算走注入的 `Clock`（缺省 `SystemClock`），
不在本模块直接读系统时间。
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from .clock import Clock, SystemClock
from .errors import ExecutionFailure
from .graph.spec import NodeFn
from .observability import safe_count, span
from .redact import redact_secrets

#: 工具历史在 state 里的默认键名。
TOOL_HISTORY_KEY = "tool_history"

#: 工具名在历史 / 消息 / 错误文本里的展示上限（模型可伪造任意长名字）。
TOOL_NAME_LIMIT = 64

#: 错误摘要里保留的脱敏信息上限（外部异常原文默认不透传）。
ERROR_SUMMARY_LIMIT = 160


# --- 工具与注册表 -------------------------------------------------------------


@dataclass(frozen=True)
class Tool:
    """一个可被 LLM 选择的工具：元数据 + 执行器。

    `parameters` 是 JSON Schema（给 LLM 看的参数描述）；`executor` 接收解析好的
    参数字典，返回值会转成文本观察值（`str` 原样，其余 JSON 序列化）。
    """

    name: str
    description: str
    parameters: Mapping[str, Any]
    executor: Callable[[Mapping[str, Any]], Any]


class ToolRegistry:
    """工具名 → `Tool` 的注册表；同名只允许注册一次（重复注册即报错）。"""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        """注册工具；非 `Tool`、空名、执行器不可调用或重名都抛异常。"""
        if not isinstance(tool, Tool):
            raise TypeError(f"只能注册 Tool 实例：{tool!r}")
        if not isinstance(tool.name, str) or not tool.name:
            raise ValueError(f"工具名必须是非空字符串：{tool.name!r}")
        if not callable(tool.executor):
            raise TypeError(f"工具执行器必须可调用：{tool.name!r} -> {tool.executor!r}")
        if tool.name in self._tools:
            raise ValueError(f"工具已注册：{tool.name!r}（检查是否重复注册）")
        self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        """按名取工具；未知工具返回 None（由循环决定是否记为错误观察值）。"""
        return self._tools.get(name)

    def names(self) -> tuple[str, ...]:
        """已注册工具名（排序）。"""
        return tuple(sorted(self._tools))

    def schemas(self) -> list[dict[str, Any]]:
        """给 LLM 的工具描述列表（按名字排序，保证提示词稳定）。"""
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "parameters": dict(tool.parameters),
            }
            for tool in (self._tools[name] for name in self.names())
        ]


# --- LLM 协议与配置 -----------------------------------------------------------


@dataclass(frozen=True)
class ToolChoice:
    """LLM 的一次决策：调工具（`tool` 非 None）或收敛（`tool is None`，终答）。"""

    tool: str | None = None
    arguments: Mapping[str, Any] = field(default_factory=dict)
    content: str = ""


class ToolCallingLLM(Protocol):
    """支持工具选择的 LLM 协议：给消息与工具描述，返回一次决策。"""

    def choose_tool(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        tools: Sequence[Mapping[str, Any]],
    ) -> ToolChoice: ...


@dataclass(frozen=True)
class ToolLoopConfig:
    """工具循环的预算与 state 接线。

    - `max_steps`：最多允许的 LLM 决策次数（每次 `choose_tool` 算一步，收敛也算）；
    - `max_seconds`：整轮循环的墙钟预算（用注入 `clock` 度量），None = 不限；
    - `result_limit`：单条工具结果的保留字符数（超限头 3/4 + 标记 + 尾 1/4）；
    - `history_key` / `final_key`：写回 state 的键名；
    - `archive`：结果被截断时以 `(tool_name, 完整原文)` 回调归档。
    """

    max_steps: int = 8
    max_seconds: float | None = None
    result_limit: int = 8192
    history_key: str = TOOL_HISTORY_KEY
    final_key: str = "final_answer"
    archive: Callable[[str, str], None] | None = None


# --- 安全摘要 -----------------------------------------------------------------


def _safe_tool_name(name: Any) -> str:
    """模型提供的工具名 → 展示用短名：脱敏、去换行、限长。

    工具名来自 LLM 输出，不可信：可能夹带凭据或超长文本。只在展示 / 记录处
    使用；查找真实工具仍用原始名字。
    """
    text = name if isinstance(name, str) else repr(name)
    text = redact_secrets(text.replace("\r", " ").replace("\n", " "))
    if len(text) > TOOL_NAME_LIMIT:
        text = text[:TOOL_NAME_LIMIT] + "…"
    return text


# --- 错误 ---------------------------------------------------------------------


class ToolLoopError(RuntimeError, ExecutionFailure):
    """工具循环相关错误的基类。"""


class ToolLoopLimitError(ToolLoopError):
    """步数 / 时间超限：消息含最后一步与原因，`records` 带已记录的观察值。"""

    def __init__(self, message: str, *, records: Sequence[Mapping[str, Any]] = ()) -> None:
        super().__init__(message)
        self.records: list[Mapping[str, Any]] = list(records)


class UnknownToolError(ToolLoopError):
    """LLM 选择了未注册的工具（由循环捕获并记为错误观察值）。"""

    def __init__(self, name: Any, available: Sequence[str] = ()) -> None:
        self.name = name
        self.available = tuple(available)
        super().__init__(f"未知工具：{_safe_tool_name(name)!r}，已注册工具 {list(self.available)}")


def _untrusted_summary(exc: BaseException) -> str:
    """外部回调（执行器 / 归档）抛出的异常 → 只留类别名 + 固定说明。

    按**产生位置**而不是异常类型判断可信度：回调里可以抛任意类型（包括
    `ToolLoopError` 及其子类），原文一律不透传（普通敏感文本绕得过凭据
    正则）。步骤、工具名等安全上下文由调用方另记。
    """
    return f"{type(exc).__name__}（异常原文已省略）"


def _diagnostic_summary(exc: ToolLoopError) -> str:
    """框架自有的诊断（在 try 之外构造）→ 脱敏限长后保留。

    仅用于本包自己生成的消息（如未知工具）；不用于任何回调抛出的异常。
    """
    kind = type(exc).__name__
    detail = redact_secrets(str(exc))[:ERROR_SUMMARY_LIMIT]
    return f"{kind}: {detail}" if detail else kind


# --- 历史归并与结果处理 -------------------------------------------------------


def tool_history_reducer(old: list, new: list) -> list:
    """append-only 归并：旧历史后接新记录（None 视为空列表，不改入参）。

    与 `graph/state.merge_state` 的 reducer 签名一致，可注册进
    `GraphSpec` 的 reducers：节点每轮只返回新增记录，历史永不覆盖。
    """
    return [*(old or []), *(new or [])]


def _result_text(value: Any) -> str:
    """工具返回值转文本：`str` 原样，其余 JSON 序列化（不可序列化对象用 str 兜底）。"""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def _truncate(text: str, limit: int) -> str:
    """超限时保留头 3/4 与尾 1/4，中间放 `…[truncated N chars]…`。

    头尾合计不超过 `limit`（标记本身不计入）；N 是被丢弃的字符数。
    """
    if limit <= 0:
        return f"…[truncated {len(text)} chars]…"
    if len(text) <= limit:
        return text
    head_len = limit * 3 // 4
    tail_len = limit - head_len
    dropped = len(text) - head_len - tail_len
    head = text[:head_len] if head_len else ""
    tail = text[-tail_len:] if tail_len else ""
    return f"{head}…[truncated {dropped} chars]…{tail}"


# --- 节点 ---------------------------------------------------------------------


def tool_loop_node(
    registry: ToolRegistry,
    llm: ToolCallingLLM,
    *,
    config: ToolLoopConfig = ToolLoopConfig(),
    clock: Clock | None = None,
    messages_key: str | None = "messages",
) -> NodeFn:
    """构造工具循环节点。

    每步：检查时间预算 → 把工具 schema 交给 `llm.choose_tool` → 收敛则写
    `final_key` 并返回；否则执行工具、记一条 `{step, tool, arguments, result,
    error}` 观察值，并把「助手决策 + 工具观察」追加进本轮消息，继续下一步。

    `messages_key` 指向 state 里的消息列表（按 Mapping 读取、深复制）作为初始
    对话；为 None 时从空对话开始。节点只读该键，不写回。

    步数按 LLM 决策计数：最多 `config.max_steps` 次 `choose_tool`；需要下一次
    决策却已用尽 → `ToolLoopLimitError`。耗时超 `config.max_seconds` 同理
    （在每次决策前、决策返回后与每次工具执行后检查；恰好等于预算不算超）。
    """
    if not isinstance(registry, ToolRegistry):
        raise TypeError(f"registry 必须是 ToolRegistry：{registry!r}")
    if not callable(getattr(llm, "choose_tool", None)):
        raise TypeError(f"llm 必须实现 choose_tool：{llm!r}")
    tick = clock if clock is not None else SystemClock()

    def tool_loop(state: Mapping[str, Any]) -> dict[str, Any]:
        started = tick.now()
        messages: list[dict[str, Any]] = []
        if messages_key is not None:
            # 深复制：LLM 对消息的原地修改不得影响 state（节点只读 messages_key）。
            messages.extend(copy.deepcopy(dict(item)) for item in state.get(messages_key) or ())
        schemas = registry.schemas()
        records: list[dict[str, Any]] = []
        last_step = "#0（尚未执行）"

        def check_deadline(step: int, phase: str) -> None:
            if config.max_seconds is None:
                return
            elapsed = (tick.now() - started).total_seconds()
            if elapsed > config.max_seconds:
                raise ToolLoopLimitError(
                    f"工具循环超出时间预算（max_seconds={config.max_seconds}）："
                    f"已耗时 {elapsed:.3f}s；当前第 #{step} 步（{phase}）；最后一步 {last_step}",
                    records=records,
                )

        for step in range(1, config.max_steps + 1):
            check_deadline(step, "决策前")
            safe_count("tool_loop.step")
            with span("tool_loop.step", step=step) as step_span:
                choice = llm.choose_tool(messages=tuple(messages), tools=tuple(schemas))
                # LLM 调用本身可能很慢：返回后立刻复检，终答与工具执行都不能绕过预算。
                check_deadline(step, "决策后")
                if choice.tool is None:
                    step_span.set_attribute("converged", True)
                    return {
                        config.history_key: records,
                        config.final_key: choice.content or None,
                    }

                arguments = dict(choice.arguments or {})
                display_name = _safe_tool_name(choice.tool)
                result = ""
                error: str | None = None
                archive_error: str | None = None
                tool = registry.get(choice.tool) if isinstance(choice.tool, str) else None
                if tool is None:
                    # 未知工具诊断在 try 之外由本包构造：只有它允许保留脱敏限长摘要。
                    error = _diagnostic_summary(UnknownToolError(choice.tool, registry.names()))
                else:
                    try:
                        full = _result_text(tool.executor(arguments))
                    except Exception as exc:  # noqa: BLE001 - 工具失败不得中断循环：记为错误观察值继续
                        error = _untrusted_summary(exc)
                        step_span.record_error(exc)
                    else:
                        result = _truncate(full, config.result_limit)
                        if config.archive is not None and len(full) > config.result_limit:
                            try:
                                config.archive(tool.name, full)
                            except Exception as exc:  # noqa: BLE001 - 归档失败不得丢弃已成功的结果
                                archive_error = _untrusted_summary(exc)

                record: dict[str, Any] = {
                    "step": step,
                    "tool": display_name,
                    "arguments": arguments,
                    "result": result,
                    "error": error,
                }
                if archive_error is not None:
                    record["archive_error"] = archive_error
                records.append(record)
                suffix = f" error={error!r}" if error else ""
                if archive_error:
                    suffix += f" archive_error={archive_error!r}"
                last_step = f"#{step} tool={display_name!r}{suffix}"
                check_deadline(step, "工具执行后")
                messages.append(
                    {
                        "role": "assistant",
                        "content": choice.content,
                        "tool": display_name,
                        "arguments": arguments,
                    }
                )
                observation = result if error is None else f"错误：{error}"
                if archive_error is not None:
                    observation = f"{observation}\n（归档失败：{archive_error}）"
                messages.append(
                    {
                        "role": "tool",
                        "name": display_name,
                        "content": observation,
                    }
                )

        raise ToolLoopLimitError(
            f"工具循环超出步数上限（max_steps={config.max_steps}）：最后一步 {last_step}",
            records=records,
        )

    return tool_loop
