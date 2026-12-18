# loop-graph-core 架构

> 版本：0.0.1（demo）· 来源：从 `game-design-workbench`（GDW）与 `bugfix-loop`（BFL）提取
> 逐文件适配记录：[../extraction-notes.md](../extraction-notes.md)

## 1. 定位与边界

框架只提供「一次迭代 = 可恢复、可人审、可版本化的图」所需的通用机制；**不包含任何领域语义**。

- IN：图规格与执行器、通用 state 容器、线程存储、门禁协议、CLI 工具箱、LLM 接入、确定性基座、预算。
- OUT：业务节点、提示词、领域 schema、模拟器、补丁工具、导出、Web/UI。

## 2. 分层

```text
下游业务（节点、提示词、领域 schema、工具）
        │ 组装（functools.partial / 闭包注入业务依赖）
┌───────▼────────────────────────────────────────────┐
│ gate 门禁协议    cli 工具箱    llm 接入               │
│ runtime 宿主接口   interaction 交互适配                │
├────────────────────────────────────────────────────┤
│ graph：spec（图规格/预算） · state · minigraph_engine │
├────────────────────────────────────────────────────┤
│ store：线程目录 · 锁 · state/快照/失败 · 工件事务 · 路径 │
├────────────────────────────────────────────────────┤
│ clock：注入式时钟与 RNG                              │
└────────────────────────────────────────────────────┘
```

依赖方向：`graph` 不依赖 `store/gate/cli`；`store` 只依赖 `clock`；`gate` 依赖 `store/runtime/clock`；
`llm` 只依赖标准库；`runtime` 依赖 `clock/interaction`。下游负责把一切组装起来。

## 3. 模块表

| 模块 | 行数 | 职责 | 来源与适配 |
|---|---|---|---|
| `clock.py` | 51 | `Clock` 协议、`SystemClock`、`FixedClock`、`seeded_rng` | GDW 原样 |
| `store.py` | ~845 | 线程目录（`app_dir` 可配）、原子写、线程锁、路径守卫、工件事务、失败/快照/history/compare/rollback | GDW 原样，仅 import 与 `app_dir` 参数化 |
| `graph/spec.py` | 82 | `GraphSpec` 数据模型、`END`、构造期校验、`longest_path`/`recursion_limit` | GDW 子集（去业务节点/路由） |
| `graph/state.py` | 60 | `merge_state`、`validate_state(limits, enums)`、`StateValidationError` | GDW 机制化（去业务键） |
| `graph/minigraph_engine.py` | 100 | 条件边/环/自环/partial 合并/步数上限/events 截尾 | GDW，import 与 limits 透传 |
| `gate.py` | 174 | `entry_node` 四入口、`gate_node` 落盘即 END、`gate_payload`、`entry.json`/`gate.json` | GDW entry/gate/common 三合一；`NodeDeps` → `Runtime`，`recoverable_phases` 改入参 |
| `interaction.py` | 52 | `Interaction` 协议、控制台/非交互适配器 | GDW cli.py 提取 |
| `cli.py` | 36 | `emit_json`、`runtime_error`、`thread_id_arg` | GDW cli.py 提取 |
| `llm.py` | 177 | provider 配置、`MockLLM`、`complete_structured`、`NodeOutputError` | GDW，删业务默认夹具 |
| `runtime.py` | 22 | `Runtime(home, clock, interaction)` | 新增的宿主接口 |

合计约 1620 行（不含 demo 与测试）。

## 4. 公共 API（v0.0.1）

```python
from loop_graph_core.clock import Clock, FixedClock, SystemClock, seeded_rng
from loop_graph_core.store import (
    DEFAULT_APP_DIR, new_thread_id, thread_dir, thread_lock,
    save_state, load_state, safe_path, staged_artifacts, save_json_atomic,
    save_failure, load_failure, save_snapshot, list_snapshots, current_snapshot,
    compare_snapshots, restore_snapshot, load_history, diff_states,
)
from loop_graph_core.graph.spec import END, GraphSpec, GraphSpecError, longest_path, recursion_limit
from loop_graph_core.graph.state import StateValidationError, merge_state, validate_state
from loop_graph_core.graph.minigraph_engine import RecursionLimitError, run_graph
from loop_graph_core.gate import (
    DEFAULT_GATE_REASON, ENTRY_MODES, GATE_FILE, entry_node, gate_node, gate_payload,
)
from loop_graph_core.runtime import Runtime
from loop_graph_core.interaction import Interaction, ConsoleInteraction, NonInteractiveInteraction
from loop_graph_core.cli import emit_json, runtime_error, thread_id_arg
from loop_graph_core.llm import (
    LLM, LLMConfig, LLMConfigError, MockLLM, NodeOutputError,
    ProviderNotImplementedError, build_llm, complete_structured, load_config,
)
```

## 5. 下游扩展点

| 扩展点 | 做法 |
|---|---|
| state | 下游自定义 `TypedDict`/`Mapping`，把 `limits`/`enums` 传给 `validate_state` 或 `run_graph` |
| 节点 | `def node(state, *, runtime, ...业务依赖)`，用 `functools.partial` 绑定 |
| 图 | 构造 `GraphSpec(entry, nodes, edges, conditional_edges)` |
| 门禁 | `entry_node(..., recoverable_phases=下游白名单)`、`gate_node` |
| 线程根 | `thread_dir(home, id, app_dir=".your-app")` |
| LLM | `MockLLM(responses=...)` 或 `load_config` + `build_llm` |
| 交互 | 实现 `Interaction`（测试用 fake，非交互用 `NonInteractiveInteraction`） |

## 6. 测试与质量门

- `tests/test_demo_e2e.py`：demo 的 run → gate → approve/reject → 快照 → 确定性。
- `tests/test_extracted_smoke.py`：store 原子写/锁、minigraph 条件边/自环、`validate_state` 上限、`app_dir`。
- `ruff check .` 全绿。
- 下游迁移时以各仓既有测试套件（GDW 1525 项）作为回归网。

## 7. 已知后续项（不在 0.0.1）

| 项 | 来源 | 说明 |
|---|---|---|
| `GDW_LLM_*` 环境变量前缀 | GDW | 尚未参数化，下游迁移时再定前缀策略 |
| minigraph 的 `Annotated` reducer 语义 | BFL `minigraph.py` | 目前采用 GDW 的简单合并；BFL 版本支持 reducer，后续评估 |
| LLM HTTP transport 与重试分类 | BFL `llm.py` | 目前采用 GDW 的 provider 解析 + mock；真实 transport 后续提取 |
| LangGraph 适配 | GDW spike | No-Go（四面 parity 未全满足），保持 minigraph |

## 8. 版本

`0.0.1`：demo 级提取，API 在 0.1.0 前可调整。
