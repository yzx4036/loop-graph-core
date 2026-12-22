# 04 架构：分层、模块、依赖、并发与测试
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 目标：说明框架如何分层、模块职责、依赖方向（无环）、并发与错误语义、测试策略。
> 版本 0.2.0 · 源码合计 9694 行 / 36 个 .py（`find src/loop_graph_core -name '*.py' | xargs wc -l`，2026-12-22 复核）。

## 1. 分层

```text
下游业务（节点、提示词、领域 schema、CLI 子命令、业务错误类型）
        │ 组装：functools.partial / 闭包注入业务依赖
┌───────▼─────────────────────────────────────────────────────┐
│ session 会话编排：run / resume / recover / 失败快照 / 快照     │
│ gate 门禁协议   cli 工具箱   artifacts 产物清单                │
│ llm 结构化协议 + transport   testing 测试基座                  │
├─────────────────────────────────────────────────────────────┤
│ graph：spec（单一真源）· state · engine（解析/编译）            │
│        minigraph_engine（零依赖）· langgraph_engine（适配）    │
├─────────────────────────────────────────────────────────────┤
│ store：线程目录 · 锁 · state/快照/失败 · 工件事务 · 路径守卫     │
│ toolkit：进程 · 仓库 · 补丁解析 · 安全落地/回滚                  │
├─────────────────────────────────────────────────────────────┤
│ clock：注入式时钟与 RNG                                       │
└─────────────────────────────────────────────────────────────┘
```

依赖方向（无环）：

- `graph` 不依赖 `store/gate/session/cli`；
- `store` 只依赖 `clock`（与标准库）；
- `gate` 依赖 `store/runtime/clock`；
- `session` 依赖 `graph/store/gate/llm/clock`；
- `toolkit` 只依赖标准库 + `toolkit` 内部；
- `llm/testing/cli` 只依赖标准库（`cli` 额外依赖 `store` 的 thread_id 校验）；
- 下游负责把一切组装起来。

## 2. 模块表

| 模块 | 行数 | 职责 | 来源 |
|---|---:|---|---|
| `clock.py` | 51 | `Clock` 协议、`SystemClock`、`FixedClock`、`seeded_rng` | GDW 原样 |
| `store.py` | 989 | 线程目录、原子写、体积守卫、线程锁（进程内互斥 + OS 锁）、路径守卫、工件事务、失败/快照/history/compare/rollback、仓库级锁目录 | GDW 提取 + BFL 锁加固 |
| `graph/spec.py` | 106 | `GraphSpec`（含 `parallel_edges`）、`END`、构造期校验、预算公式 | GDW 子集 |
| `graph/state.py` | 122 | `merge_state`（reducer）、`validate_state`（未知键/上限/枚举）、`extract_reducers`、`schema_keys` | GDW 机制化 + BFL reducer |
| `graph/minigraph_engine.py` | 210 | BSP 超步执行、条件边/环、fan-out/fan-in、`apply_superstep`（两引擎共用的合并真源）、phase/events、异常现场 | GDW + 参数化 |
| `graph/compiled.py` | 31 | 统一 `CompiledGraph(engine, invoke)` | 新增 |
| `graph/engine.py` | 88 | `LOOP_ENGINE` 解析、`compile_graph` 分派 | 新增（BFL runtime 思路） |
| `graph/langgraph_engine.py` | 278 | `GraphSpec → LangGraph StateGraph` 适配（单通道批次 reducer + 包装器；并行多出边） | 新增（BFL graph/parity 思路） |
| `gate.py` | 177 | `entry_node` 四入口、`gate_node`、`gate.json` | GDW 三合一 |
| `interaction.py` | 52 | `Interaction` 协议、控制台/非交互适配器 | GDW |
| `runtime.py` | 28 | `Runtime(home, clock, interaction, app_dir)` | 新增 |
| `cli.py` | 58 | `Parser`（退出码 1）、`emit_json(out=)`、`runtime_error`、`thread_id_arg` | GDW + BFL |
| `llm.py` | 900 | 结构化协议、`MockLLM`、校验重问、真实 transport（OpenAI 兼容 / Anthropic）、错误分类与重试、`.env`、前缀参数化 | GDW + BFL |
| `session.py` | 439 | run/resume/recover、失败分类与 `failure.json`、快照、私有键落盘、inspect、result 投影 | GDW 机制化 + BFL 冲突拒绝 |
| `redact.py` | 24 | 诊断文本的密钥脱敏（llm 与 session 共用） | 新增 |
| `artifacts.py` | 117 | 产物扫描/清单/导出/路径解析 | GDW finalize/common |
| `testing.py` | 128 | 确定性 AST 守卫、`FakeInteraction` | GDW tests |
| `toolkit/process.py` | 47 | `run_cmd` | BFL |
| `toolkit/repo.py` | 137 | 路径守卫、有界读取、grep、沙箱副本 | BFL |
| `toolkit/patch.py` | 446 | unified diff 解析、`-p1` 路径语义、系统 patch 探测 | BFL |
| `toolkit/apply.py` | 536 | 补丁预检、备份清单、原子落地、全量校验回滚 | BFL |

## 3. 双引擎适配（核心架构决策）

**问题**：LangGraph 不提供本框架的 state 语义（深拷贝隔离、逐步校验、phase/events、
失败现场）；GDW 的 spike 因此判 No-Go，而 BFL 直接把语义外包给引擎。

**方案**：LangGraph 只负责图拓扑与调度，state 放在单一通道 `data` 里，由包装器实现框架语义：

```text
GraphSpec ──compile_graph──► minigraph：run_graph（语义基准）
                        └──► langgraph：StateGraph(_LoopChannel) + _wrap_node/_wrap_router
```

- 包装器职责：phase 注入、深拷贝、保留键检查、partial 校验、批次 reducer 合并、events 记账、
  失败现场记录、路由目标校验、END 哨兵映射、`GraphRecursionError → RecursionLimitError`。
- 好处：LangGraph 的调度/校验/未来能力（checkpointer、interrupt）保留；语义权益不外流。
- 代价：state 不作为 LangGraph 的多通道（不用它原生的 per-key reducer；并行分支的合并由
  框架的批次 reducer 在单通道里完成，见 `15-native-parallel-adr.md` §2）；这是为 parity
  与可移植性付的代价，记录在 `design-freeze`。

## 4. 并发与锁

| 层级 | 机制 | 说明 |
|---|---|---|
| 线程 | `<thread_dir>/.lock` | 进程内 mutex → OS 咨询锁（flock / msvcrt）→ inode 复检 |
| 仓库 | `<home>/<app>/locks/repo-<sha256[:16]>/.lock` | apply/revert 同一仓库跨线程串行化 |
| 锁序 | 线程锁 → 仓库锁 | 所有入口同一顺序，避免死锁 |
| 纯读 | 不加锁 | `inspect` / `compare` / `load_history` |
| 超时 | `LOOP_THREAD_LOCK_TIMEOUT`（缺省 10s） | 非法值显式报错，不静默回退 |

## 5. 错误分层

| 层 | 例 | 退出码 | 记录 |
|---|---|---|---|
| 参数 / 用法 | 非法 thread_id、未知引擎、参数越界 | 1 | stderr（stdout 为空） |
| 业务失败 | 下游定义的 BusinessError | 由下游决定（常见 0） | state + result JSON |
| 运行错误 | 节点异常、引擎错误、锁超时、state 超限 | 1 | `state=failed` + `failure.json` + stderr |

框架不判断业务好坏；`failed` 是业务终态还是运行错误由下游 CLI 折算。

## 6. 安全

- 只写 `--home` 下线程目录与显式 `--out`；`safe_path` 拒绝绝对路径、空段、`.`/`..`、符号链接。
- 补丁落地：只接受 modify/create；拒绝 delete/rename/copy/mode/binary/symlink/submodule；
  目标或父级符号链接、路径逃逸一律拒绝；写入前备份并校验，失败整体回滚；
  非 git 树缺系统 `patch` 时 fail closed。
- LLM 密钥：`LLMConfig.api_key` 的 `repr=False`；`failure.json` 的 traceback 脱敏。
- 外部命令（`run_cmd`）执行的是调用方给的命令：任务输入必须来自可信来源（下游文档责任）。

## 7. 测试策略

| 层 | 断言 | 位置 |
|---|---|---|
| 双引擎 parity | trace / 终态 / 异常 / 失败现场 / 副作用 / reducer / 并行 / 递归边界 | `tests/test_engine_parity.py` |
| 会话与恢复 | run/resume/recover、失败元数据、冲突、自动审批、旧检查点 | `tests/test_session.py` |
| 图与并行 | 规格校验、BSP 超步、fan-out/fan-in、重放入口 | `tests/test_parallel.py` |
| 存储与锁 | 原子写、体积上限、锁 deadline、快照/回滚、路径安全 | `tests/test_store_robustness.py`、`tests/test_extracted_smoke.py` |
| LLM / 订阅 / 登录 | 重试分类、脱敏、CLI 兜底、登录探测 | `tests/test_llm_transport.py`、`tests/test_subscription.py`、`tests/test_provider_login.py` |
| 工具链 | 补丁解析/落地/回滚、repo 助手、子进程边界 | `tests/test_toolkit_*.py` |
| 文档对账 | 03-interfaces 里的示例导入在真实包中存在 | `tests/test_interfaces_doc.py` |
| 示例端到端 | `full_demo` 全部子命令与总剧本 | `tests/test_full_demo.py` |

合计读数随环境变化：本机全量 `pytest -q` 见 design-freeze §4。离线（未装 langgraph）时
parity 用例显式 skip（`tests/conftest.py` 的 `required` 标记保证关键用例不会静默少跑），
其余测试不受影响。

## 8. 文档地图

| 文档 | 内容 |
|---|---|
| [00-product](00-product.md) | 定位、用户、非目标、成功标准、三锻位置 |
| [01-requirements](01-requirements.md) | FR/NFR、可测判据、追踪矩阵 |
| [02-graph](02-graph.md) | 图规格、state 语义、双引擎 parity、门禁/恢复、并发 |
| [03-interfaces](03-interfaces.md) | Python API、CLI 契约、JSON 形状、环境变量 |
| [04-architecture](04-architecture.md) | 本文：分层、模块表、适配、并发、安全、测试 |
| [05-milestones](05-milestones.md) | 里程碑与出口读数 |
| [06-scaffold-guide](06-scaffold-guide.md) | 下游从零启动指南 |
| [07-langgraph-native](07-langgraph-native.md) | LangGraph 原生能力评估（checkpointer/interrupt/并行/流式） |
| [15-native-parallel-adr](15-native-parallel-adr.md) | 原生能力 ADR：并行 Go / interrupt·checkpointer No-Go；并行分支契约 |
| [design-freeze](design-freeze.md) | 定案、遗留项、门禁读数 |
| [usage](../usage.md) | 安装、demo、库用法、排障 |
| [upstream-audit](../audit/upstream-audit.md) | 两仓审计与反哺矩阵 |

## 9. 已知后续项

| 项 | 说明 |
|---|---|
| 下游迁移 | GDW（测试回归网）与 BFL 迁移到本框架，各自既有测试全绿 |
| LangGraph 原生能力 | 并行分支已实施（`parallel_edges` + BSP 超步 + 批次 reducer，ADR 15）；checkpointer / interrupt 维持 No-Go，若重开需重新设计 parity 契约 |
| LLM 流式输出 | 已提供 `stream()`（SSE，首块前可重试）；结构化协议仍是一次性调用 |
| 多语言 / 多平台 CI | 建议矩阵：Linux/macOS/Windows × Python 3.10/3.12/3.14 |
