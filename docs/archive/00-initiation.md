# loop-graph-core 立项书：从两个下游仓提取的迭代图框架

> 日期：2026-12-18 · 状态：立项草稿（待命名确认与设计轮）
> 来源仓：`bugfix-loop@f0f1c25`（3061 行）、`game-design-workbench@2253b5f`（6554 行）

## 1. 一句话定位

一个零运行时依赖的 Python「迭代图框架」：把一次长流程迭代（生成 → 验证 → 评审 → 修订 → 人审门禁）跑成
**可恢复、可人审、可版本化**的图。默认内置 minigraph 执行器，LangGraph 为可选适配。

不是领域工具：它不知道「游戏设计」或「补丁修复」，只提供图、状态、线程存储、门禁、CLI 契约与 LLM 接入。
下游是两个业务仓：`bugfix-loop`、`game-design-workbench`。

## 2. 证据：两个下游仓正在重复实现同一批机制

| 能力 | bugfix-loop | game-design-workbench | 判决 |
|---|---|---|---|
| minigraph 执行器 | `minigraph.py`（132 行） | `graph/minigraph_engine.py`（89 行） | IN |
| 图组装 / 路由 | `graph.py`（81 行） | `graph/spec.py`（319 行） | IN（spec 数据模型） |
| State 容器与上限 | `state.py`（62 行） | `graph/state.py`（193 行） | IN（通用容器；业务键由下游定义） |
| LLM provider + mock + 重试 | `llm.py`（428 行） | `llm.py`（244 行） | IN |
| 线程目录 / state 原子写 / 锁 | `runner.py` 内（threads_root、thread_lock、save/load_state） | `store.py`（839 行） | IN |
| gate / resume / entry 分流 | `runner.py` 内（resume、inspect） | `entry/gate/cli` | IN |
| 失败快照 + recover | `runner.py` 内（`_save_failure_snapshot`） | `cli.py` + `store.py` | IN |
| 迭代快照 / compare / rollback | `runner.py` 内 | `store.py` | IN |
| 产物事务提交 | `tools.py`（apply/revert） | `store.staged_artifacts` | IN |
| 路径守卫 | `tools.py` | `store.safe_path` / `common` | IN |
| recursion 预算 | `runner._recursion_limit` | `graph/spec.py` | IN |
| CLI JSON / 退出码 / `--home` | `cli.py`（134 行） | `cli.py`（1145 行，含业务） | IN（kit 部分） |
| 确定性 clock / rng | `runtime.py`（71 行） | `clock.py` | IN |
| mock fixtures / golden | `tests/` | `tests/` | IN（testing kit） |
| 业务节点与提示词 | `nodes.py`（397 行） | `graph/nodes/*`（15 文件） | OUT |
| 领域数据与 schema | 业务 state 键 | `brief.py`、`sim/schema.py`、`lenses.py` | OUT |
| 工具（补丁生成/落地） | `tools.py`（598 行） | — | OUT |
| 模拟器与分析器 | — | `sim/*`（1124 行） | OUT |
| export / brief | — | `export.py`、`brief.py` | OUT |

## 3. 抽取判据

- **IN**：两个下游仓各有一份实现，或一仓有而另一仓设计上需要；与领域无关；有明确验收面。
- **OUT**：只服务单一下游的业务语义、领域数据、提示词、工具体。

## 4. 能力边界（MVP）

**IN**：GraphSpec 与 minigraph 执行器、通用 state 容器（含上限/枚举校验）、ThreadStore（目录/原子写/锁/快照/compare/rollback/失败快照）、Gate/Resume 协议（entry_mode 四入口）、CLI kit（`--home`、JSON stdout、退出码分层、result schema）、LLM kit（provider 解析、mock、结构化输出重试）、确定性 kit（注入 clock/rng）、recursion 预算、工件事务与路径守卫、testing kit（mock 夹具/golden）。

**OUT**：
- 不替代 LangGraph，不实现并行/子图/interrupt/checkpointer（MVP）。
- 不含任何业务节点、领域 schema、提示词、模拟器、补丁工具、导出。
- 不做 Web/服务端/UI。
- 不做多租户数据库存储（线程目录即状态）。

## 5. 公共 API 草案（待设计轮冻结）

```python
from loop_graph_core.graph import END, GraphSpec, RecursionLimitError, run_graph
from loop_graph_core.store import ArtifactCommitError, ThreadStore
from loop_graph_core.gate import EntryMode, GateDecision
from loop_graph_core.cli import add_home_argument, emit_json, runtime_error
from loop_graph_core.llm import LLMConfig, MockLLM, complete_structured, load_config
from loop_graph_core.determinism import Clock, FixedClock, SystemClock, seeded_rng
from loop_graph_core.budget import longest_path, recursion_limit
```

最小下游示例（形态示意）：

```python
spec = GraphSpec(
    entry="entry",
    nodes={"entry": entry_fn, "work": work_fn, "gate": gate_fn},
    edges={"gate": END},
    conditional_edges={"entry": route_entry},
)
store = ThreadStore(home=Path("."))
store.save_state("demo-1", run_graph(spec, state, max_steps=recursion_limit(3, 3)))
```

## 6. 目标仓库结构（草案）

```text
loop-graph-core/
├── pyproject.toml              # 零运行时依赖；langgraph 为 optional extra
├── src/loop-graph-core/
│   ├── graph/                  # spec、state、minigraph、可选 langgraph 适配
│   ├── store/                  # 线程、锁、快照、失败、工件事务、路径
│   ├── gate/                   # entry 模式、gate.json、resume
│   ├── cli/                    # JSON 输出、退出码、home、result 组装
│   ├── llm/                    # provider、mock、结构化重试
│   ├── determinism/            # clock、rng
│   ├── budget/                 # recursion 公式
│   └── testing/                # mock fixtures、golden 工具
├── schemas/                    # task.schema.json、result.schema.json
├── tests/
└── docs/design/
```

## 7. 里程碑（设计轮之后）

| 迭代 | 内容 | 出口 |
|---|---|---|
| L0 立项 | 本文 | 命名确认、范围冻结 |
| L1 设计轮 | 三锻设计：00~06 文档 + Codex 对抗 | 0 阻断 |
| L2 核心图与状态 | graph/state/determinism/budget | 框架单测 |
| L3 持久化与安全 | store/工件/路径/失败/快照 | 故障注入 |
| L4 门禁与接口 | gate/resume/cli/result schema | M2 式出口 |
| L5 LLM 与测试基座 | provider/结构化/mock/golden | 离线全流程 |
| L6 下游迁移 | game-design-workbench → bugfix-loop | 两仓既有测试全绿 |
| L7 0.1 发布 | 文档、版本、README | 从零跑通 |

迁移顺序：先 gdw（有 1525 个测试可作回归网），再 bugfix-loop（runner 业务耦合深，需先切分）。

## 8. 风险

| 风险 | 缓解 |
|---|---|
| 两仓语义漂移（gdw 的浅合并/引擎记账 vs bugfix 的 runner 耦合） | L1 设计轮先对齐契约，写 parity 场景 |
| 过度抽象 | 严格执行 IN/OUT 判据，只抽两仓同时需要的 |
| 下游迁移回归 | 每仓迁移以既有测试套件为门；分阶段、可回退 |
| 版本兼容 | 语义变更必须有 parity 测试与 CHANGELOG |
| 命名 | 已定名 `loop-graph-core`（2026-12-18） |

## 9. 成功标准

- game-design-workbench 与 bugfix-loop 都改为依赖该框架，且各自既有测试全绿。
- 框架自身零运行时依赖，公开 API 有独立测试与文档。
- 新下游（第三个迭代型业务仓）可以不复制 store/gate/cli/llm 就接入。

## 10. 下一步

1. ~~确认名称与仓库位置~~：已定名 `loop-graph-core`，仓库在 `~/_Proj/_LangGraphProj/loop-graph-core`。
2. 下游迁移与真实 LLM transport 提取（见 §11 后续项）。
3. 需要时再补三锻设计轮做 API 冻结。

## 11. 提取结果（v0.0.1-demo，2026-12-18）

不重新设计、不重写，直接从两仓提取：

| 模块 | 行数 | 来源 |
|---|---|---|
| `store.py` | ~845 | GDW `store.py` 原样（仅 1 处 import + `app_dir` 参数化） |
| `clock.py` | 51 | GDW 原样 |
| `llm.py` | 177 | GDW `llm.py`（删业务默认夹具） |
| `gate.py` | 174 | GDW `graph/nodes/{entry,gate,common}.py`（`NodeDeps`→`Runtime`，phase 白名单改入参） |
| `graph/minigraph_engine.py` | 100 | GDW（import 与 limits 透传） |
| `graph/spec.py` | 82 | GDW 子集：`GraphSpec`/`END`/预算公式 |
| `graph/state.py` | 60 | GDW 机制化：`limits`/`enums` 改入参 |
| `interaction.py` | 52 | GDW `cli.py` 交互适配器 |
| `cli.py` | 36 | GDW `cli.py` 工具箱 |
| `runtime.py` | 22 | 新增宿主接口 |

- BFL 本轮只作参考：其 `minigraph.py` 的 reducer 语义、`llm.py` 的 HTTP transport 与重试分类记录为后续提取项。
- 最小 demo：`examples/minimal_demo`（entry → work → gate），run 停门禁 → resume approve/reject → inspect --history。
- 验证读数：`pytest` 9 passed；`ruff` 全绿；demo run `rc=0`（awaiting_approval）、approve `rc=0`（done，2 条快照）、reject 计数 +1；同 seed 结果一致。
- 文档：[01-architecture](01-architecture.md)、[02-usage](02-usage.md)、[../extraction-notes.md](../extraction-notes.md)。

### 后续项

| 项 | 说明 |
|---|---|
| `GDW_LLM_*` 前缀参数化 | 框架环境变量仍沿用来源仓前缀 |
| BFL minigraph reducer | 评估是否替换为支持 `Annotated` 的引擎 |
| BFL LLM transport | 真实 HTTP provider 与错误分类 |
| 下游迁移 | GDW（1525 测试回归网）→ BFL |
| LangGraph 适配 | No-Go 维持，不承诺 |

