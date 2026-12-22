# 09 迭代 8：per-task DAG 动态构图（#8）与工具调用循环（#9）
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 目标：把静态 `GraphSpec` 扩展成「每个任务自带 DAG」的编排骨架，并提供 LLM 驱动的工具循环原语。
> 所有新增都是可选的：旧静态 `GraphSpec` 行为不变（#8 验收项）。
> 决策由编排层在无人值守批次中拍板；有疑问回看 GitHub #8 / #9 与本文。

## A. #8 per-task DAG（`graph/dag.py`）

### 数据模型

```python
DAG_SCHEMA_VERSION = 1
DAG_STATE_KEY = "dag"

class DagError(GraphSpecError): ...          # 继承现有 ValueError 族

_UNSET = object()

@dataclass(frozen=True)
class DagTransition:
    source: str
    target: str
    key: str                    # state 键
    equals: Any = _UNSET        # 二选一
    one_of: tuple[Any, ...] = () # 二选一

@dataclass(frozen=True)
class DagNode:
    id: str
    type: str
    params: Mapping[str, Any] = field(default_factory=dict)

@dataclass(frozen=True)
class DagSpec:
    entry: str
    nodes: Mapping[str, DagNode]
    edges: tuple[tuple[str, str], ...] = ()
    transitions: tuple[DagTransition, ...] = ()
    schema_version: int = DAG_SCHEMA_VERSION

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DagSpec
    def to_dict(self) -> dict[str, Any]
```

JSON 形状（`nodes` 用列表以便发现重复 id）：

```json
{
  "schema_version": 1,
  "entry": "collect",
  "nodes": [{"id": "collect", "type": "collect", "params": {}}],
  "edges": [["collect", "judge"]],
  "transitions": [
    {"source": "judge", "target": "fix", "key": "phase", "equals": "fix"},
    {"source": "judge", "target": "report", "key": "phase", "one_of": ["ok", "done"]}
  ]
}
```

### 校验（`from_dict` 里做，错误消息带节点 id / 边）

1. `schema_version` 必须是 int 且 `<= DAG_SCHEMA_VERSION`；更高版本报「请升级框架」。
2. `entry` 必须是已知节点。
3. 重复节点 id、重复边、自环 → 报错。
4. 边 / 条件转移引用未知节点（悬空边）→ 报错。
5. 环（静态边 + 条件转移一起判）→ 报错（per-task DAG 必须无环）。
6. 从 entry 沿所有边不可达的节点（悬空节点）→ 报错。
7. 同一 source 不得同时有静态边与条件转移（与 `GraphSpec` 同口径）。
8. 条件转移必须恰好给 `equals` 或 `one_of` 之一。
9. 同一 source 多条条件转移：允许，按声明顺序求值，首个命中生效。

### 构图

```python
NodeFactory = Callable[[DagNode], NodeFn]

class NodeRegistry:
    def register(self, type_name: str, factory: NodeFactory) -> None
    def resolve(self, type_name: str) -> NodeFactory   # 未知类型 → DagError（含已注册类型）
    def types(self) -> tuple[str, ...]

def build_graph(dag: DagSpec, registry: NodeRegistry, *, required: Collection[str] = ()) -> GraphSpec
```

- `required`：下游声明的门禁节点 id 必须存在，缺 → `DagError`（下游不能被项目 DAG 绕过门禁）。
- 无出边的终止节点自动补 `edges[node] = END`。
- 条件转移编译为 `RouterFn` 闭包：按声明顺序判定；无命中抛 `DagRoutingError`（含 source、key、实际值）。
- 节点 `NodeFn` 由 `factory(node)` 生成；`params` 原样交给工厂。

### state 持久化与 inspect

```python
def dag_to_state(dag: DagSpec) -> dict[str, Any]   # {DAG_STATE_KEY: dag.to_dict()}
def dag_from_state(state: Mapping[str, Any]) -> DagSpec
```

带 schema 版本；下游 inspect 直接读 `state["dag"]`。

### 定位与扩展点（基础骨架，下游可扩展）

DAG 是框架的一等概念，不是外挂工具：

- **一等导出**：`DagSpec` / `DagNode` / `DagTransition` / `NodeRegistry` / `build_graph` / `dag_to_state` / `dag_from_state` 全部从 `loop_graph_core.graph` 导出；`GraphSpec` 仍是执行器的输入，DAG 是它的数据化来源（`build_graph` 产物可直接 `compile_graph` 走双引擎）。
- **state 骨架**：DAG 作为标准 state 字段（`DAG_STATE_KEY`）随线程持久化、可 inspect、可回放；下游不用自造一套。
- **下游扩展面**（无需改框架）：
  1. **节点类型**：`NodeRegistry.register(type, factory)`，工厂拿到整个 `DagNode`（含 `params`），自定义节点随意扩展；
  2. **转移条件**：内建 `equals` / `one_of`；下游可注册命名判定函数（`PredicateRegistry`，与节点注册同风格），DAG 里写 `{"when": "predicate_name"}`，保持 JSON 可序列化；
  3. **任意元数据**：`DagNode.params` 与 `DagSpec.metadata`（自由 Mapping）原样透传，`to_dict` / `from_dict` 往返不丢；
  4. **schema 版本**：`schema_version` 供下游演进自己的 DAG 方言；契约 = 必须是正整数且不高于框架当前版本（`bool`/非整数/`<1`/更新版本都拒绝），`from_dict` 与 `build_graph` 两个入口同口径（直接构造的 `DagSpec` 也逃不掉校验）。
- **不提供**：可视化编辑器、下游业务语义（issue 非目标）。

### CLI（`full_demo`）

- `python -m full_demo dag validate --spec <json>`
- `python -m full_demo dag run --spec <json> --home <dir> --thread-id <id>`
- 内置 demo registry：`collect` / `judge` / `fix` / `report`（judge 用 `phase` 条件转移）。
- 仓库内示例 spec（`examples/full_demo/dags/`），同一 CLI 跑出不同阶段序列。

## B. #9 工具调用循环原语（`tool_loop.py`）

```python
TOOL_HISTORY_KEY = "tool_history"

@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: Mapping[str, Any]              # JSON Schema
    executor: Callable[[Mapping[str, Any]], Any]

class ToolRegistry:
    def register(self, tool: Tool) -> None
    def get(self, name: str) -> Tool | None
    def schemas(self) -> list[dict[str, Any]]  # 给 LLM 的工具描述

@dataclass(frozen=True)
class ToolChoice:
    tool: str | None = None                    # None = 收敛（终答）
    arguments: Mapping[str, Any] = field(default_factory=dict)
    content: str = ""                         # 终答文本

class ToolCallingLLM(Protocol):
    def choose_tool(self, *, messages: Sequence[Mapping[str, Any]],
                    tools: Sequence[Mapping[str, Any]]) -> ToolChoice: ...

@dataclass(frozen=True)
class ToolLoopConfig:
    max_steps: int = 8
    max_seconds: float | None = None
    result_limit: int = 8192                   # 单条结果字符上限（超限头尾保留）
    history_key: str = TOOL_HISTORY_KEY
    final_key: str = "final_answer"
    archive: Callable[[str, str], None] | None = None  # (tool_name, full_text)

class ToolLoopError(RuntimeError): ...
class ToolLoopLimitError(ToolLoopError): ...   # 带最后一步与原因
class UnknownToolError(ToolLoopError): ...

def tool_history_reducer(old: list, new: list) -> list   # append-only，供 GraphSpec reducers
def tool_loop_node(registry: ToolRegistry, llm: ToolCallingLLM, *,
                   config: ToolLoopConfig = ToolLoopConfig(),
                   clock: Clock | None = None,
                   messages_key: str | None = "messages") -> NodeFn
```

节点行为：

- 每步把工具 schema 交给 `llm.choose_tool`；`tool is None` 收敛，写 `final_key`。
- 工具结果：`str` 直接用，其余 `json.dumps(ensure_ascii=False, default=str)`；超过 `result_limit` 时头 3/4 + `…[truncated N chars]…` + 尾 1/4；`archive` 给定时以完整原文回调归档。
- 执行器异常 / 未知工具：记一条带 `error` 的观察值并继续（不中断循环）。
- 步数超 `max_steps` 或耗时超 `max_seconds`（用注入 `clock`，缺省 `SystemClock`）→ `ToolLoopLimitError`，消息含最后一步与原因。
- 返回 partial：`{history_key: [新增记录...], final_key: 终答或 None}`；历史记录形如
  `{"step", "tool", "arguments", "result", "error"}`。
- 与 `graph/state` 的 reducer 兼容：`tool_history_reducer` 可注册进 `GraphSpec(reducers=...)`，历史 append-only。

## 测试与验收

- #8：解析/校验/构图单测（环、未知类型、悬空边、重复、不可达、required 缺失、条件路由无命中）+ 双引擎一致 + demo CLI 两个 DAG 阶段序列不同 + 旧静态 GraphSpec 回归。
- #9：scripted LLM 连续调 2 个工具后收敛、超步数明确失败、工具异常继续、未知工具继续、截断 + 归档、时间预算（fake clock）、reducer 合并、schema 列表。
