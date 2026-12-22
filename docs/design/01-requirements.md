# 01 需求：功能与非功能（可测判据）

> 目标：把框架承诺写成带编号、可执行验证的需求；每条都有落点与测试证据。
> 口径：`FR` 功能需求，`NFR` 非功能需求；「判据」必须能落到命令或断言。
> 版本说明：§1 / §2 是 0.1.0 的基线需求（ID 保留，落点与证据按现行仓库校正）；
> 0.3 / 0.4 线追加的能力见 §1.1。**当前适用版本：0.4 开发线（`0.4.0.dev0`）**；
> 版本状态见 [README](../README.md#版本状态)。

## 1. 功能需求

| ID | 需求 | 判据（可执行） | 落点 | 证据 |
|---|---|---|---|---|
| FR-01 | 图规格是单一真源，构造期校验引用完整 | entry 不存在 / 边指未知节点 / 同节点双出边 → `GraphSpecError` | `graph/spec.py` | `tests/test_engine_parity.py`（非法引用场景） |
| FR-02 | LangGraph 为默认引擎（已安装时），可强制降级 | `LOOP_ENGINE` 未设且装了 langgraph → `langgraph`；`=minigraph` → `minigraph` | `graph/engine.py` | `test_engine_resolution` |
| FR-03 | 非法引擎值 / 强制未安装的引擎必须显式报错 | 抛 `ValueError` / `RuntimeError`（含安装提示） | `graph/engine.py` | 同上；`test_langgraph_missing_is_explicit` |
| FR-04 | 两引擎语义一致：trace、终态、异常类型、失败现场 | 同一 spec 在两引擎上的观测相等 | `graph/langgraph_engine.py` | `tests/test_engine_parity.py`（全部 parity 场景） |
| FR-05 | 节点入参深拷贝：原地修改不泄漏 | 节点改 state 后，初始 state 与终态不变 | 两引擎 | `test_in_place_mutation_isolation_parity` |
| FR-06 | 逐步校验：未知键 / 枚举 / 列表上限 | 节点返回非法 partial → `StateValidationError` | `graph/state.py` | `test_partial_validation_parity`（4 例） |
| FR-07 | reducer 合并（缺省整键覆盖） | `Annotated[list, operator.add]` 字段追加 | `graph/state.py` | `test_reducer_parity` |
| FR-08 | 引擎维护 `phase` / `events`（环形截断） | 节点不得返回这两个键；events 保留上限 | 两引擎 | `test_partial_validation_parity`、`test_events_tail_is_capped_in_both_engines` |
| FR-09 | recursion 超限：错误码 `recursion_limit` + 失败现场 | 两引擎都抛 `RecursionLimitError`，`exc.state` 一致 | 两引擎 | `test_recursion_limit_parity` |
| FR-10 | 线程存储：原子写、体积守卫、线程锁、路径守卫、工件事务、快照/回滚 | 超 256KB 拒绝且旧文件不变；锁超时；`../` 拒绝 | `store.py` | `tests/test_extracted_smoke.py`、`tests/test_store_robustness.py` |
| FR-11 | 锁加固：进程内互斥、inode 复检、空闲线程目录清理 | 同进程两次加锁超时；无 state 时目录被清理 | `store.py` | `tests/test_store_robustness.py` |
| FR-12 | 会话编排：run / approve / reject / recover / auto-approve | 状态与失败快照符合契约 | `session.py` | `tests/test_session.py`（12 项） |
| FR-13 | 失败快照：`failure.json` 字段完整、traceback 脱敏、recover_count 续算 | 字段集与值；不可恢复/超限 → `RecoverRefusedError` | `session.py` | `test_failure_snapshot_then_recover`、`test_recover_refused_*` |
| FR-14 | 落盘视图丢弃 `_` 私有键，非 JSON 值显式报错 | `_llm` 不出现在 state.json | `session.py` | `test_private_state_keys_are_not_persisted` |
| FR-15 | 产物清单：扫描、排除元数据、拒绝链接；可导出 | 清单内容精确；导出保留相对路径 | `artifacts.py` | `tests/test_artifacts.py` |
| FR-16 | LLM：结构化协议 + mock + 真实 transport（两类 provider）+ 重试分类 | 500/503 重试，401 不重试，429 尊重 `Retry-After` | `llm.py` | `tests/test_llm_transport.py`（12 项） |
| FR-17 | 配置前缀可参数化（缺省 `LOOP_LLM`） | 同一函数读 `GDW_LLM` 前缀也成立 | `llm.py` | `test_load_config_prefix` |
| FR-18 | 补丁工具链：解析、`-p1` 路径语义、沙箱、备份/回滚 | delete/symlink/声明不一致/坏备份全部拒绝 | `toolkit/*` | `tests/test_toolkit_patch.py`（15 项） |
| FR-19 | 确定性与测试基座：AST 守卫、交互 fake | 框架自身 src 无直接非确定性调用 | `testing.py` | `tests/test_testing_kit.py` |
| FR-20 | 可运行 demo：run/resume/inspect/engine，双引擎可切 | demo 各子命令 `rc=0`（或预期的 1） | `examples/full_demo`（独立发行） | `tests/test_full_demo.py` |

### 1.1 0.3 / 0.4 追加能力

| ID | 需求 | 判据（可执行） | 落点 | 证据 |
|---|---|---|---|---|
| FR-21 | per-task DAG：JSON 规格编译执行、谓词/转移、DAG 记账 | 规格往返一致；非法规格 → `DagError` | `graph/dag.py` | `tests/test_dag.py` |
| FR-22 | 工具循环：有界步数、收敛判定、未知工具错误 | 超步数 → `ToolLoopLimitError` | `tool_loop.py` | `tests/test_tool_loop.py` |
| FR-23 | 调试协议：DAP 分帧 / 请求响应、CDP 客户端与传输注入 | 分帧错误可控；超时/关闭分类清楚 | `debug/{dap,cdp}.py` | `tests/test_dap.py`、`tests/test_cdp.py` |
| FR-24 | 订阅直连 provider：HTTP 通道与 CLI 兜底、错误分类 | 5xx 瞬时、4xx 永久；CLI 兜底同口径 | `subscription.py` | `tests/test_subscription.py` |
| FR-25 | provider 登录探测：多后端、超时清理、表格解析 | 未登录 → `ProviderLoginError` | `provider_login.py` | `tests/test_provider_login.py` |
| FR-26 | 上下文检索：关键词 / 段落检索与路径守卫 | 逃逸路径拒绝；结果限条数 | `context.py` | `tests/test_context.py` |
| FR-27 | 框架配置：mapping 解析 / 序列化、未知字段策略、显式类型校验 | `from_mapping` 往返一致；未知字段 `reject` 或收进 `extra`；非法值抛 `ConfigError` | `config.py`（`FrameworkConfig`） | `tests/test_config.py`、`14-framework-config.md` |
| FR-28 | 决策原语：题型、启发式 / LLM 判定、严格解析 | 非法 payload → `DecisionError` | `decision.py` | `tests/test_decision.py` |
| FR-29 | 并行分支（BSP 超步）：fan-out/fan-in、同键 reducer、歧义写拒绝 | 两引擎 parity；每超步计 1 步预算 | `graph/{spec,minigraph_engine,langgraph_engine}.py` | `tests/test_parallel.py`、`tests/test_engine_parity.py` |
| FR-30 | 可观测性钩子：可注入 adapter、span / count / observe、安全元数据 | 钩子失败不影响业务 | `observability.py` | `tests/test_observability.py` |
| FR-31 | 统一异常层级：根 `LoopGraphError` + 五个分类标记 | 旧捕获写法仍有效；类名与第一基类不变 | `errors.py` | `tests/test_errors.py` |
| FR-32 | 恢复一致性：失败元数据随 state 原子提交、双授权、失败超步重放 | state 内含新格式失败元数据的检查点：诊断文件丢失仍可 recover；旧格式检查点仍依赖 `failure.json` | `session.py` | `tests/test_session.py` |

## 2. 非功能需求

| ID | 需求 | 判据 | 证据 |
|---|---|---|---|
| NFR-1 | 运行时零依赖 | `dependencies = []`；未装 langgraph 时 `minigraph` 可跑 | `pyproject.toml`；`test_engine_resolution` |
| NFR-2 | 可移植 | Python ≥3.10；POSIX/Windows 锁分支；路径不硬编码 | `store.py` 的 `os.name` 分支；CI 矩阵建议（`05-milestones`） |
| NFR-3 | 可恢复 | 每步 state 落盘；失败检查点保留已完成进度 | `session.py`；`test_failure_snapshot_then_recover` |
| NFR-4 | 可审计 | stdout 单 JSON；错误写 stderr 且退出码 1 | `cli.py`；`tests/test_full_demo.py` |
| NFR-5 | 安全 | 只写 home 下线程目录与显式 out；拒绝 `..`/绝对路径/符号链接 | `store.safe_path`；`toolkit` 测试 |
| NFR-6 | 确定性 | 时间与随机只经注入的 clock / rng；AST 守卫 | `clock.py`；`tests/test_testing_kit.py` |
| NFR-7 | 小对象 state | 体积上限 256KB，超限即失败不截断 | `store.save_state`；`test_save_state_max_bytes_leaves_old_file` |
| NFR-8 | 文档可启动 | 按 `06-scaffold-guide` 从零能跑通 demo | 本文件集 |

## 3. 追踪矩阵（需求 → 模块 → 测试）

| 需求组 | 模块 | 测试文件 |
|---|---|---|
| FR-01~09 | `graph/*` | `tests/test_engine_parity.py` |
| FR-10~11 | `store.py` | `tests/test_extracted_smoke.py`、`tests/test_store_robustness.py` |
| FR-12~14 | `session.py`、`gate.py` | `tests/test_session.py`、`tests/test_full_demo.py` |
| FR-15 | `artifacts.py` | `tests/test_artifacts.py` |
| FR-16~17 | `llm.py` | `tests/test_llm_transport.py` |
| FR-18 | `toolkit/*` | `tests/test_toolkit_patch.py` |
| FR-19 | `testing.py` | `tests/test_testing_kit.py` |
| FR-20 | `examples/full_demo` | `tests/test_full_demo.py` |
| FR-21~32 | 见 §1.1 的落点列 | 见 §1.1 的证据列 |

## 4. 验收口径

```bash
.venv/bin/pytest -q      # 期望：全部通过（无 langgraph 时 parity 只跑 minigraph）
.venv/bin/ruff check .   # 期望：All checks passed
```

- 基线读数（0.1.0）：`96 passed`；`ruff` 全绿。
- 需求变更必须先改本表，再改代码与测试（三锻 C 段的验收依据就是本表）。
