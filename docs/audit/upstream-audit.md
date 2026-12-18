# 上游双仓全面审计与反哺矩阵

> 审计对象：`bugfix-loop`（BFL，3061 行 src）与 `game-design-workbench`（GDW，8070 行 src）。
> 审计方式：逐文件通读 + 行数/入口实证；结论只认当前工作树代码，不认旧任务书的口径
> （例：BFL 设计任务书 F9 曾记「LLM 无重试」，当前 `llm.py` 已带错误分类与退避重试）。
> 反哺落点：`loop-graph-core` 0.1.0。逐文件提取记录见 [../extraction-notes.md](../extraction-notes.md)。

## 1. 两仓定位对照

| | bugfix-loop | game-design-workbench |
|---|---|---|
| 领域 | 缺陷修复循环（分类→定位→复现→补丁→验证→评审→门禁→落地） | 游戏设计迭代（构想→机制→数值→证据→评审→修订→门禁→导出） |
| 图引擎 | **LangGraph 优先**，ImportError 降级零依赖 minigraph（`runtime.py:9-61`） | 单引擎 minigraph；LangGraph spike 判 **No-Go**（`docs/spike-langgraph.md`） |
| 状态 | `TypedDict` + `Annotated` reducer（`state.py:14-62`） | `TypedDict` + 业务键/上限/枚举（`graph/state.py:17-104`） |
| 持久化 | `runner.py` 自管线程目录/锁/失败快照/补丁落地 | `store.py` 完整线程存储（原子写/锁/快照/回滚） |
| LLM | 三 provider，urllib 直连，错误分类 + 重试 + `.env`（`llm.py`） | 三 provider，结构化协议 + mock + 校验重问（`llm.py`） |
| 人审 | CLI `resume`，gate 只落状态（`README.md` 设计说明） | entry 四入口 + gate 落盘即 END（`02-graph.md §5`） |

两仓对同一批机制各写了一遍，但**取舍相反**（引擎策略）或**深浅不同**（锁、状态、LLM），
这正是本框架要收敛的分歧。

## 2. bugfix-loop 逐模块审计

| 模块 | 行数 | 能力 | 判决 | 反哺落点 |
|---|---:|---|---|---|
| `runtime.py` | 71 | 引擎解析：`BUGFIX_ENGINE` 强制 / 自动选择；未安装明确报错 | **IN** | `graph/engine.py`（`LOOP_ENGINE`） |
| `minigraph.py` | 132 | LangGraph `StateGraph` 的零依赖子集；`Annotated` reducer 提取 | **IN（机制）** | `graph/state.py::extract_reducers` + 双引擎 reducer 合并；不搬第二个图 API（本框架以 `GraphSpec` 为单一真源） |
| `graph.py` | 81 | 用同一组节点函数驱动 LangGraph 装配 | **IN（模式）** | `graph/langgraph_engine.py` 的适配思路 + parity 测试场景 |
| `state.py` | 62 | `TypedDict` state，`artifacts`/`log` 用 `operator.add` | **IN（机制）** | `extract_reducers` / `schema_keys` / `merge_state(reducers=...)` |
| `llm.py` | 428 | OpenAI 兼容 / Anthropic transport；瞬时/永久错误分类；指数退避；`Retry-After`；`.env` | **IN** | `llm.py`（`ChatLLM` + `OpenAICompatLLM` + `AnthropicLLM` + `StructuredChatAdapter`） |
| `runner.py` | 1141 | 线程目录/锁/冲突拒绝/失败快照；apply/revert（备份清单、全量校验、原子恢复） | **IN（机制）** | 锁加固 → `store.py`；失败快照/会话 → `session.py`；补丁落地 → `toolkit/apply.py` |
| `tools.py` | 598 | `run_cmd`、路径守卫、unified diff 解析、仓库沙箱、grep/关键词 | **IN** | `toolkit/{process,repo,patch}.py` |
| `nodes.py` | 397 | bug 领域节点与提示词 | OUT | 领域语义，不进入框架 |
| `cli.py` | 134 | CLI 契约（stdout 单 JSON / 退出码 1） | **IN（部分）** | `cli.py::Parser`（用法错误也退出 1）与 `emit_json(out=...)`；业务子命令不搬 |
| `tests/test_engine_parity.py` | 329 | 双引擎端到端 parity（归一化后逐字段相等；recursion 只要求「是否超限」一致） | **IN（模式）** | `tests/test_engine_parity.py`（更强：异常类型与失败现场也一致） |
| `docs/threeforge-integration.md` | 42 | 三锻 A/B/C 段接线（补丁候选 → 对抗 → 人审落地） | **IN（文档模式）** | `design/06-scaffold-guide.md` 的三锻章节 |

## 3. game-design-workbench 逐模块审计

| 模块 | 行数 | 能力 | 判决 | 反哺落点 |
|---|---:|---|---|---|
| `clock.py` | 51 | 注入时钟 + 单一 RNG 工厂 | 已提取 | `clock.py` |
| `store.py` | 858 | 线程目录、原子写、线程锁、路径守卫、工件事务、失败/快照/history/compare/rollback | 已提取 | `store.py`（本轮再加固） |
| `graph/spec.py` | 328 | 图规格单一真源；recursion 预算 | 已提取（子集） | `graph/spec.py` |
| `graph/state.py` | 193 | 通用容器 + 上限/枚举机制 | 已提取（机制化） | `graph/state.py`（补未知键与 reducer） |
| `graph/minigraph_engine.py` | 89 | 顺序执行 spec | 已提取 | `graph/minigraph_engine.py` |
| `graph/nodes/{entry,gate,common}.py` | 141+?+99 | 人审入口分流、门禁落盘、产物路径守卫 | 已提取 | `gate.py` + `artifacts.py` |
| `cli.py` | 1145 | 会话编排：锁内 invoke、失败记录、recover 门禁、快照、result 契约 | **IN（机制）** | `session.py`（`run_thread` / `resume_thread` / `failure_record` / `project`） |
| `llm.py` | 387 | 结构化协议、mock 查表、校验重问 | 已提取 | `llm.py` |
| `graph/nodes/finalize.py` | 185 | 产物清单 `artifacts.json` 作为提交点；扫描而非信任 state | **IN（机制）** | `artifacts.py::collect_artifacts/write_manifest` |
| `export.py` | 400 | 导出 GDD 片段 / 数值表 / 原型包 | **IN（最小机制）** | `artifacts.py::export_artifacts`（通用复制 + 路径守卫）；GDD/数值表属领域 |
| `tests/test_determinism.py` | 186 | AST 级确定性守卫（识别 import 别名） | **IN（testing kit）** | `testing.py::find_nondeterminism_violations/scan_nondeterminism` |
| `tests/conftest.py` | 102 | `FakeInteraction` 等测试替身 | **IN（testing kit）** | `testing.py::FakeInteraction` |
| `brief.py` / `lenses.py` / `sim/*` / `templates/*` / `graph/nodes/*`（其余） | 数千 | 游戏设计领域：brief、透镜、模拟 DSL、四档原型、模板 | OUT | 领域语义，不进入框架 |
| `docs/design/00..06` | — | 三锻文档范式（产品/需求/图/接口/架构/里程碑/定案） | **IN（文档范式）** | 本仓 `docs/design/` 全套 |

## 4. 两仓分歧与裁定

| # | 分歧 | BFL | GDW | 本框架裁定 |
|---|---|---|---|---|
| D1 | 是否接入 LangGraph | LangGraph 优先，minigraph 降级 | spike No-Go，单引擎 | **LangGraph 作为执行器，state 语义仍归框架**；parity 用测试锁定（`02-graph.md §4`） |
| D2 | state 合并 | `Annotated` reducer | 浅合并 + 业务校验 | 两者都要：缺省整键覆盖，`reducers` 可注入；reducer 从 TypedDict 提取 |
| D3 | 未知 state 键 | LangGraph 静默丢弃；minigraph 保留 | 拒绝 | **拒绝**（两引擎一致，`allowed_keys`） |
| D4 | 线程锁 | 进程内 mutex + OS 锁 + inode 复检 | 仅 OS 锁 | 采用 BFL 的加固版，错误类型统一为 `LockTimeoutError` |
| D5 | 失败现场 | 覆盖保存 state 并追加日志 | `failure.json` + `exc.state` 检查点 | 采用 GDW：state 为准，`failure.json` 只作诊断；两引擎都附 `exc.state` |
| D6 | 补丁落地 | 完整实现（备份/回滚/全量校验） | 无 | 提取为 `toolkit`（与线程 state 解耦） |
| D7 | 环境变量前缀 | `BUGFIX_LLM_*` | `GDW_LLM_*` | 参数化前缀，缺省 `LOOP_LLM`；下游可传自己的 |

## 5. 反哺清单（本轮实现）

| 能力 | 新落点 | 验证 |
|---|---|---|
| 引擎解析 + 自动降级 | `graph/engine.py` | `tests/test_engine_parity.py::test_engine_resolution` |
| LangGraph 适配（深拷贝/逐步校验/phase/events/异常映射） | `graph/langgraph_engine.py` | `tests/test_engine_parity.py`（13 项） |
| reducer 合并（含 TypedDict 提取） | `graph/state.py` | 同上 `test_reducer_parity` |
| 未知键拒绝 | `graph/state.py` | 同上 `test_partial_validation_parity` |
| 进程内互斥 + inode 复检 + 空闲清理 | `store.py::thread_lock` | `tests/test_store_robustness.py` |
| 仓库级锁目录 | `store.py::repo_lock_dir` | `tests/test_store_robustness.py` |
| 快照元数据可注入（去业务键） | `store.py::save_snapshot(meta=...)` | `tests/test_store_robustness.py` |
| 会话编排（run/resume/recover/失败快照/自动审批） | `session.py` | `tests/test_session.py`（12 项） |
| 私有键不落盘 | `session.py::persistable_state` | `tests/test_session.py` |
| 产物清单 / 导出 | `artifacts.py` | `tests/test_artifacts.py` |
| LLM 真实 transport + 重试分类 | `llm.py` | `tests/test_llm_transport.py`（12 项） |
| 补丁解析 / 路径守卫 / 沙箱 / 安全落地 | `toolkit/*` | `tests/test_toolkit_patch.py`（15 项） |
| 确定性守卫 + 交互 fake | `testing.py` | `tests/test_testing_kit.py` |

## 6. 有意不提取（OUT）

| 项 | 出处 | 理由 |
|---|---|---|
| 业务节点、提示词、领域 state 键 | BFL `nodes.py`、GDW `graph/nodes/*` | 只服务单一领域；框架不定义「游戏设计」或「补丁修复」 |
| brief / 透镜 / 模拟 DSL / 四档原型 / 模板 | GDW `brief.py`、`lenses.py`、`sim/*`、`templates/*` | 领域语义；下游自己的业务包 |
| verify 的「测试先红后绿」语义 | BFL `nodes.verify` | 依赖 `test_cmd` 与业务判定；可作为下游示例，不是框架契约 |
| GitHub Issue / 三锻任务书格式 | BFL `docs/.threeforge/*` | 流程文档，不是运行时能力；其范式只影响本仓文档结构 |
| GDW 的 `GDW_ENGINE` 单引擎策略 | GDW `cli.py:94` | 被 D1 裁定取代；保留为历史结论 |

## 7. 审计读数

- 上游仓只读：未修改、未复制业务代码；反哺代码均在新仓重写/适配。
- 当前仓验证：`pytest -q` → 96 passed；`ruff check .` → All checks passed。
- 双引擎 demo：`engine` → `{"engine": "langgraph"}`；`--engine minigraph|langgraph` 同 seed 的
  `work_value` 与 `events` 一致。
