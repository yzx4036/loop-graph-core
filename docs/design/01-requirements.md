# 01 需求：功能与非功能（可测判据）

> 目标：把框架承诺写成带编号、可执行验证的需求；每条都有落点与测试证据。
> 口径：`FR` 功能需求，`NFR` 非功能需求；「判据」必须能落到命令或断言。

## 1. 功能需求

| ID | 需求 | 判据（可执行） | 落点 | 证据 |
|---|---|---|---|---|
| FR-01 | 图规格是单一真源，构造期校验引用完整 | entry 不存在 / 边指未知节点 / 同节点双出边 → `GraphSpecError` | `graph/spec.py` | `tests/test_engine_parity.py`（非法引用场景） |
| FR-02 | LangGraph 为默认引擎（已安装时），可强制降级 | `LOOP_ENGINE` 未设且装了 langgraph → `langgraph`；`=minigraph` → `minigraph` | `graph/engine.py` | `test_engine_resolution` |
| FR-03 | 非法引擎值 / 强制未安装的引擎必须显式报错 | 抛 `ValueError` / `RuntimeError`（含安装提示） | `graph/engine.py` | 同上；`test_langgraph_missing_is_explicit` |
| FR-04 | 两引擎语义一致：trace、终态、异常类型、失败现场 | 同一 spec 在两引擎上的观测相等 | `graph/langgraph_engine.py` | `tests/test_engine_parity.py`（13 项） |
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
| FR-20 | 最小可运行 demo：run/resume/inspect/engine，双引擎可切 | 6 条 CLI 路径 `rc=0`（或预期的 1） | `examples/minimal_demo` | `tests/test_demo_e2e.py`（6 项） |

## 2. 非功能需求

| ID | 需求 | 判据 | 证据 |
|---|---|---|---|
| NFR-1 | 运行时零依赖 | `dependencies = []`；未装 langgraph 时 `minigraph` 可跑 | `pyproject.toml`；`test_engine_resolution` |
| NFR-2 | 可移植 | Python ≥3.10；POSIX/Windows 锁分支；路径不硬编码 | `store.py` 的 `os.name` 分支；CI 矩阵建议（`05-milestones`） |
| NFR-3 | 可恢复 | 每步 state 落盘；失败检查点保留已完成进度 | `session.py`；`test_failure_snapshot_then_recover` |
| NFR-4 | 可审计 | stdout 单 JSON；错误写 stderr 且退出码 1 | `cli.py`；`tests/test_demo_e2e.py` |
| NFR-5 | 安全 | 只写 home 下线程目录与显式 out；拒绝 `..`/绝对路径/符号链接 | `store.safe_path`；`toolkit` 测试 |
| NFR-6 | 确定性 | 时间与随机只经注入的 clock / rng；AST 守卫 | `clock.py`；`tests/test_testing_kit.py` |
| NFR-7 | 小对象 state | 体积上限 256KB，超限即失败不截断 | `store.save_state`；`test_save_state_max_bytes_leaves_old_file` |
| NFR-8 | 文档可启动 | 按 `06-scaffold-guide` 从零能跑通 demo | 本文件集 |

## 3. 追踪矩阵（需求 → 模块 → 测试）

| 需求组 | 模块 | 测试文件 |
|---|---|---|
| FR-01~09 | `graph/*` | `tests/test_engine_parity.py` |
| FR-10~11 | `store.py` | `tests/test_extracted_smoke.py`、`tests/test_store_robustness.py` |
| FR-12~14 | `session.py`、`gate.py` | `tests/test_session.py`、`tests/test_demo_e2e.py` |
| FR-15 | `artifacts.py` | `tests/test_artifacts.py` |
| FR-16~17 | `llm.py` | `tests/test_llm_transport.py` |
| FR-18 | `toolkit/*` | `tests/test_toolkit_patch.py` |
| FR-19 | `testing.py` | `tests/test_testing_kit.py` |
| FR-20 | `examples/minimal_demo` | `tests/test_demo_e2e.py` |

## 4. 验收口径

```bash
.venv/bin/pytest -q      # 期望：全部通过（无 langgraph 时 parity 只跑 minigraph）
.venv/bin/ruff check .   # 期望：All checks passed
```

- 基线读数（0.1.0）：`96 passed`；`ruff` 全绿。
- 需求变更必须先改本表，再改代码与测试（三锻 C 段的验收依据就是本表）。
