# design-freeze：定案、遗留项与门禁读数

> 目标：冻结 0.1.0 的架构决策，记录未收口项与验证读数；后续变更必须先改本文件。
> 版本状态：`0.8.0.dev0`，最新发布标签为 `v0.7.0`。自 `v0.7.0` 起执行 [ADR 20](20-compatibility-contract.md) 兼容升级契约。
> 统一版本状态表见 [README](./../README.md#版本状态)。

## 1. 定案

| # | 决策 | 结论 | 依据 |
|---|---|---|---|
| D1 | 引擎策略 | **LangGraph 为执行器，state 语义归框架**；minigraph 为零依赖基准与降级 | 两仓分歧（BFL LangGraph 优先 / GDW No-Go）的根因是语义外包；适配器 + parity 测试同时满足两边 |
| D2 | 合并语义 | 缺省整键覆盖；`reducers` 可注入；TypedDict 的 `Annotated` 可提取 | BFL 用 reducer、GDW 用浅合并，都是下游需要 |
| D3 | 未知 state 键 | 拒绝（`allowed_keys`） | GDW 拒绝、LangGraph 静默丢弃；丢弃会造成隐性数据丢失 |
| D4 | 线程锁 | 进程内 mutex → OS 咨询锁 → inode 复检 | BFL 已发现同进程线程不被 OS 锁排除 |
| D5 | 失败现场 | state 为准，`failure.json` 只作诊断；两引擎都附 `exc.state` | GDW 的判读；LangGraph 原生不携带 |
| D6 | 补丁工具链 | 进入框架 `toolkit`，与线程 state 解耦 | BFL 的通用机制；下游落地补丁都要它 |
| D7 | 环境变量前缀 | 参数化，缺省 `LOOP_LLM`；引擎 `LOOP_ENGINE`；锁 `LOOP_THREAD_LOCK_TIMEOUT` | 去掉 GDW/BFL 的仓名硬编码 |
| D8 | 图规格 | `GraphSpec` 是单一真源，两引擎都从它编译 | 避免两套图声明漂移 |
| D9 | 门禁 | `gate → END` 静态边；审批在下一个进程；recover 目标由 `state["recover_phase"]` 注入 | GDW 的跨进程机制，不依赖 checkpointer |
| D10 | 引擎缺省 | 装了 LangGraph 就默认用它 | BFL 的「LangGraph project first」；GDW 的 No-Go 被 D1 取代 |
| D11 | 包形态 | `src` layout；示例 CLI `full_demo` 是独立发行（`loop-graph-full-demo`），仅仓库内安装 | 现状 + #50 G17 |
| D13 | 版本口径 | 开发线 `X.Y.Z.devN`（当前 `0.4.0.dev0`），tag 只打正式号；release 强制 tag / pyproject / `__version__` / 构建文件名一致 | #50 P01/P03：dev 与已发布 tag 同号会误导版本判断 |
| D14 | 示例发行 | `full_demo` 独立发行 `loop-graph-full-demo`（`examples/full_demo/`），不进核心 wheel | #50 G17：示例包不塞给所有用户；CI 仍安装它做端到端测试 |
| D15 | 兼容升级契约 | **自 v0.7.0 起禁止破坏性升级**：公共 API、持久化、配置仅向后兼容增量；不兼容需求改走新并行入口 | ADR 20 + `scripts/check-compatibility.py` 门禁 |
| D16 | 功能/demo 同步 | **修改或新增框架公开能力必须同步更新 `examples/full_demo`（或对应 demo）与测试，作为验收证据**；`scripts/check-demo-sync.py` 门禁读 `examples/full_demo/DEMO_COVERAGE.json`，缺 demo/测试判 adjust/no-go。**门禁边界**：可自动拦截「新增公开模块未登记（精确文件路径集合比较，含包 `__init__.py`）」「demo 完整命令路径未注册」「测试选择器指向的 `def test_...` 不存在」；**修改已有公开能力的 demo/测试同步不能靠静态清单检测 diff，由 main 验收 + Codex 对抗 + `tests/test_full_demo.py` 总剧本覆盖元测试共同保证**。**适用范围仅限本框架仓 `loop-graph-core`**（框架源码/示例改动）；下游业务仓或独立新工程按需自行决定，不受本门禁约束 | 规则来源：小贤哥确认「修改、新增框架功能后同步更新 demo，当作测试验证」；CI/release 只在本仓执行 |
| D12 | 并行分支执行 | **Go（ADR 15 取代 0.2 的 No-Go）**：BSP 超步执行（每超步计 1 步预算，frontier 全量跑完再合并）；同键并行写按节点名升序应用 reducer，无 reducer 的歧义写拒绝；`GraphSpec.parallel_edges` 表达 fan-out | 商业底座需要多路生成/验证；契约 `15-native-parallel-adr.md` §2，实现 #38/#37 |

## 2. 已知差异（不是缺陷，但必须记录）

| # | 差异 | 影响 | 处理 |
|---|---|---|---|
| K2 | 并行分支的 state 合并由框架的批次 reducer 完成（`data` 单通道，不外包给 LangGraph 原生通道 reducer） | 并行节点的调用顺序仍受线程调度影响；state / events / 合并顺序确定 | 换取 parity 与可移植性；ADR 15、02 §4.1 |
| K3 | `events` 不接受调用方 reducer | 下游不能自定义 events 合并 | 引擎拥有记账权；文档化 |
| K4 | 补丁落地依赖系统 `patch`（非 git 树） | 无 patch 的环境只能预览解析 | fail closed + 平台化安装提示 |

## 3. 遗留项（状态回填于 2026-12-20）

| # | 项 | 说明 | 入口 |
|---|---|---|---|
| O1 | 下游迁移 | GDW 已迁移；BFL 的图装配与 LLM 层已并入 main，存储/锁/会话与补丁工具链待 BFL 收口 | `05-milestones` 0.3 并行线 |
| O2 | LangGraph 原生能力 | 0.4：并行分支 **Go 已实施**（ADR 15 取代 0.2 的 No-Go 结论）；interrupt / checkpointer 维持 No-Go | 已收口（并行） |
| O3 | LLM 流式 | 已交付：`llm.stream()`（SSE、首块前重试、读取上限、脱敏），0.2.0 | 已收口 |
| O4 | CI 矩阵 | 已交付：3 OS × Python 3.10/3.12/3.14 + langgraph 作业（`.github/workflows/ci.yml`） | 已收口 |
| O5 | API 冻结 | 已定稿：分层与弃用策略见 §3-C，随 0.2.0 发布 | 已收口 |
| O6 | 包发布 | **已推翻（2026-12-22，#31）**：发布到 PyPI（Trusted Publishing）；商业底座需要标准安装渠道。仓库侧已就绪，外部前置与启用步骤见 §3-B | 仓库侧就绪；PyPI 侧配置待所有者 |
| O7 | `Runtime` 扩展 | 定案：不加（§3-B T4，业务依赖用 `partial`/闭包注入） | 已收口 |
| O8 | 补丁 verify | 定案：不做通用 verify（§3-B T5；将来若做走中性 `probe_patch`） | 已收口 |
| O9 | 异常层级 | 已交付（#36，2026-12-22）：根 `LoopGraphError` + 五个分类标记，类名与旧捕获语义不变，见 §3-D | 已收口 |

## 3-B. 迭代 2 口径（T4/T5/T6 · 已定案 2026-12-19）

> 拍板原则（小贤哥）：**框架性简约、偏底层**才灵活——框架只提供机制，不押注业务工作流；
> 不为单个下游增加长期旋钮。四项决策的完整选项分析见本轮会话记录。

| # | 决策 | 结论 | 理由 |
|---|---|---|---|
| T4 | `Runtime` 是否内置 `rng` / `llm` | **不加**：Runtime 保持宿主接口（home/clock/interaction/app_dir），业务依赖用 `partial`/闭包注入 | 框架不定义下游的 LLM 协议与随机策略；RNG 按每次 invoke 构造比挂在长期 Runtime 上更安全 |
| T5 | 通用补丁 verify 助手 | **不做**：「测试先红后绿」依赖 `test_cmd` 与业务判定；`toolkit` 已提供沙箱/解析/落地三件机制 | 带判决的验证是业务；若将来有需求，形态应是中性的 `probe_patch`（只给 before/after 读数，不给结论） |
| T6 | 0.2 API 分层 | 见 §3-C | 先分层，冻结在 BFL 迁移反馈之后 |
| BFL `phase` 冲突 | BFL 改用独立控制字段（如 `mode`） | **BFL 改字段名**，框架不支持可配置 `phase_key`/`events_key` | `phase` 是框架的公共记账契约；为单个下游加永久旋钮违背简约原则。旧 state 用兼容读取过渡 |
| LangGraph 原生能力 | interrupt / checkpointer / 并行 | **0.4：并行 Go（已实施，ADR 15 取代 0.2 结论）；interrupt / checkpointer 维持 No-Go** | 并行由 `parallel_edges` + BSP 超步 + 批次 reducer 落地；interrupt 与门禁协议重复且依赖 checkpointer；checkpointer 会与现有 store 形成第二套检查点真源 |
| 包发布 | PyPI 凭据 | **已推翻（2026-12-22，#31）：发布到 PyPI**，商业底座需要标准安装渠道。仓库侧已就绪：`.github/workflows/release.yml` 走 Trusted Publishing（OIDC，不保存 token）。启用步骤：① PyPI 侧为 `loop-graph-core` 加 trusted publisher（项目尚未创建时加 pending publisher）：Owner `yzx4036`、Repository `loop-graph-core`、Workflow `release.yml`、Environment `pypi`；② 仓库变量 `PYPI_TRUSTED_PUBLISHING=true`；③ 推 `v*` tag（或手动触发）。未启用前下游仍用 git tag / Release wheel | 凭据不再阻塞（OIDC）；只差 PyPI / 仓库侧一次性配置 |

## 3-C. API 稳定度分层（T6 草案）

| 层 | 模块 / 符号 | 承诺 |
|---|---|---|
| **稳定（0.x 内尽量不动）** | `graph`：`GraphSpec`/`END`/`compile_graph`/`run_graph`/`merge_state`/`validate_state`/`recursion_limit`；`store`：线程路径/锁/state/快照；`session`：`run_thread`/`resume_thread`/`inspect_thread`；`gate`：`entry_node`/`gate_node`/`gate_payload`；`clock`；`cli` | 破坏性变更需一个 minor 版本公告 + 迁移说明 |
| **实验（可能调整）** | `llm` transport（`ChatLLM`/provider/错误类）；`toolkit`（patch/apply）；`artifacts`；`testing` | 可随时调整；测试与文档同步 |
| **内部** | `_` 前缀；`graph.langgraph_engine` 的内部包装器；`graph.minigraph_engine` 的记账细节 | 无承诺 |

**弃用策略**：0.x 内不静默删除；先在本文件与 CHANGELOG 记录，再保留至少一个 minor 版本。语义变更必须有 parity 测试。

## 3-D. 异常层级（#36 · 定案 2026-12-22）

框架自有异常统一挂在根 `LoopGraphError` 下，并挂一个分类标记（多继承 mixin）。实现入口
`src/loop_graph_core/errors.py`；具体异常类仍声明在各自模块，类名与导入路径不变。

```text
Exception
└── LoopGraphError                     # except LoopGraphError 兜住全部框架异常
    ├── ConfigFailure                  # 配置 / 声明 / 规格 / 调用参数
    ├── ExecutionFailure               # 运行时执行（图、工具循环、补丁、采样）
    ├── ProtocolFailure                # 调试 / 传输协议（DAP、CDP）
    ├── StorageFailure                 # 存储 / 锁 / 会话 / 工件 / 存储路径守卫
    └── ExternalServiceFailure         # 外部服务（LLM transport、provider 登录）
```

具体异常 = 原第一基类 + 分类标记（例：`class ConfigError(ValueError, ConfigFailure)`）：

| 分类 | 异常 | 原第一基类 | 模块 |
|---|---|---|---|
| ConfigFailure | `ConfigError` | `ValueError` | `config` |
| | `GraphSpecError` | `ValueError` | `graph.spec` |
| | `DagError` | `GraphSpecError` | `graph.dag` |
| | `DagRoutingError` | `DagError` | `graph.dag` |
| | `LLMConfigError` | `ValueError` | `llm` |
| | `ProviderNotImplementedError` | `RuntimeError` | `llm` |
| | `PathEscapeError` | `ValueError` | `context` |
| | `DecisionError` | `ValueError` | `decision` |
| ExecutionFailure | `StateValidationError` | `ValueError` | `graph.state` |
| | `RecursionLimitError` | `RuntimeError` | `graph.minigraph_engine` |
| | `NodeOutputError` | `RuntimeError` | `llm` |
| | `ToolLoopError` | `RuntimeError` | `tool_loop` |
| | `ToolLoopLimitError` | `ToolLoopError` | `tool_loop` |
| | `UnknownToolError` | `ToolLoopError` | `tool_loop` |
| | `PatchApplyError` | `RuntimeError` | `toolkit.apply` |
| | `SamplingError` | `RuntimeError` | `monitor` |
| ProtocolFailure | `DAPError` | `RuntimeError` | `debug.dap` |
| | `CDPError` | `RuntimeError` | `debug.cdp` |
| StorageFailure | `StoreError` | `RuntimeError` | `store` |
| | `LockTimeoutError` | `StoreError` | `store` |
| | `ThreadConflictError` | `StoreError` | `store` |
| | `StateTooLargeError` | `StoreError` | `store` |
| | `ThreadIdError` | `ValueError` | `store` |
| | `UnsafePathError` | `ValueError` | `store` |
| | `ArtifactCommitError` | `RuntimeError` | `store` |
| | `ArtifactPathError` | `RuntimeError` | `artifacts` |
| | `SessionError` | `RuntimeError` | `session` |
| | `ThreadNotFoundError` | `SessionError` | `session` |
| | `ThreadStateError` | `SessionError` | `session` |
| | `RecoverRefusedError` | `ThreadStateError` | `session` |
| ExternalServiceFailure | `LLMError` | `RuntimeError` | `llm` |
| | `LLMTransientError` | `LLMError` | `llm` |
| | `LLMPermanentError` | `LLMError` | `llm` |
| | `LLMResponseError` | `LLMError` | `llm` |
| | `ProviderLoginError` | `RuntimeError` | `provider_login` |
| | `LoginBackendError` | `RuntimeError` | `provider_login` |

**兼容承诺**：

1. 类名与第一基类不变：`except ValueError` / `except RuntimeError` / `except LLMError` 等旧写法继续有效；分类只增加可捕获面，不缩小。
2. 分类标记是纯标记：不加状态、不覆盖方法、不改变 `str(exc)` / `args` / 抛出位置。
3. 新增根 `LoopGraphError`：`except LoopGraphError` 兜住全部框架异常；分类用于粗分诊（如 `except StorageFailure`）。
4. 子类自动继承父类分类（如 `DagError` → `ConfigFailure`）；单个类只挂一个分类，按异常语义归属而非原基类。
5. 新异常必须继承 `LoopGraphError`（经分类标记）并在本表登记；`tests/test_errors.py` 枚举全仓异常类核对登记完整性。

**迁移说明**：旧代码无需改动。想收窄捕获时，把 `except Exception` 换成 `except LoopGraphError`，或按分类捕获；需要兼容旧行为时继续捕获原基类即可。

## 3-E. 可观测性钩子（#35 · 定案 2026-12-22）

零硬依赖的结构化日志 / 指标 / tracing 注入点，实现入口 `src/loop_graph_core/observability.py`。
命名与签名沿用 OpenTelemetry 习惯（`span` / `set_attribute` / `record_error`），但**不 import otel**：
下游自己适配（OTel tracer、Prometheus 计数器 / 直方图、stdlib logging 或 JSON 日志）。

```python
class Span(Protocol):        # span 句柄
    def set_attribute(self, key: str, value: Any) -> None: ...
    def record_error(self, exc: BaseException) -> None: ...

class Observability(Protocol):   # 下游可注入自己的实现
    def log(self, level: str, message: str, **fields: Any) -> None: ...
    def count(self, name: str, value: int = 1, **tags: Any) -> None: ...
    def observe(self, name: str, value: float, **tags: Any) -> None: ...
    def span(self, name: str, **attributes: Any) -> AbstractContextManager[Span]: ...

set_observability(obs)       # 换实现并返回旧值；None 恢复 no-op
get_observability()          # 当前实现（缺省 NoopObservability）
span(name, **attributes)     # 便捷入口：自动记耗时 + 异常 record_error；钩子失败不影响业务
```

埋点（只读观测，不改变行为；no-op 默认零副作用）：

| 模块 | 埋点 |
|---|---|
| `graph/compiled.py` | `invoke` span `graph.invoke`（engine / node_count / duration_ms；`CompiledGraph` 新增可选字段 `node_count`，不参与执行语义） |
| `session.py` | `run_thread` span `session.run_thread`；`resume_thread` span `session.resume_thread` + count `session.resume`（decision） |
| `store.py` | `save_state` count（outcome）+ observe（bytes / duration_ms）；`thread_lock` count（outcome）+ observe（wait_ms）；不记路径 |
| `llm.py` | `post_json_with_retry` span `llm.complete` + observe（duration_ms）+ count（retry 单独计）；`_stream_with_retry` span `llm.stream` 同理 |
| `tool_loop.py` | 每步 count `tool_loop.step` + span `tool_loop.step`（step / converged；工具异常 `record_error`） |
| `provider_login.py` | CLI 探测 span `provider_login.auth_list`（timeout_s；不含输出） |

安全边界：fields / tags / attributes 只放安全元数据，不记录凭据、prompt 原文、文件内容或路径。

## 4. 门禁读数（0.4 开发线，2026-12-23 复核）

> 0.2.0 的历史读数已删除（命令指向已删除的示例包）；CI 的现行命令以
> `.github/workflows/*.yml` 为准，本节只记本机读数。

| # | 命令 | 读数 |
|---|---|---|
| 1 | `pytest -q` | `1021 passed, 34 skipped`（未装 langgraph：parity 用例显式 skip） |
| 2 | `pytest -q`（langgraph venv） | `1056 passed, 5 skipped` |
| 3 | `ruff check .` | `All checks passed!` |
| 4 | `mypy src` | `Success: no issues found in 38 source files` |
| 5 | `pytest -q --cov=loop_graph_core` | 总覆盖率 `84.68%`（2026-12-23 本机；模块级下限见 `[tool.loop-graph-core.coverage]`） |
| 6 | `python -c "import loop_graph_core; print(loop_graph_core.__version__)"` | `0.4.0.dev0` |
| 7 | `python -m full_demo graph engine`（wheel 安装、仓库外） | `{"engine": "minigraph"}` |

> 覆盖率口径：branch coverage，`source = ["loop_graph_core"]`（`[tool.coverage.run]`）。总阈值 `fail_under = 70` 在 `[tool.coverage.report]`；模块级下限在 `[tool.loop-graph-core.coverage]`，由 `scripts/check-coverage.py` 在 CI 的 coverage 作业执行。
> 读数与环境有关：无系统 `patch` 可执行文件时补丁落地用例跳过，读数更低——属环境缺陷，应补环境而不是降阈值。

> 类型检查口径（#34）：mypy，起步宽松（`[tool.mypy]`：`check_untyped_defs` / `ignore_missing_imports` / `warn_unused_ignores`，不追求 strict，逐步收紧）；只查框架源码 `src/`，examples/tests 起步不查。CI 的 lint 作业跑 `mypy src`。

环境：Windows（win32），Python 3.11.0，ruff 0.17.8，langgraph 1.3.5（可选 venv）。

### 4.1 测试稳定性与 skip 口径（0.4 线，#51）

- **模块级覆盖率门禁**（T01）：`[tool.loop-graph-core.coverage]` 登记关键模块下限，
  CI 的 coverage 作业用 `scripts/check-coverage.py` 读 `coverage.json` 检查
  （store ≥72、session ≥88、subscription ≥88、toolkit/repo ≥90、toolkit/process ≥95；
  `graph/langgraph_engine.py` 因覆盖取决于是否安装 langgraph，不登记，由 test-langgraph 覆盖）。
  补测前后读数（2026-12-22 本机）：总计 82.02% → 83.91%，toolkit/repo 29% → 98.21%，
  toolkit/process 69% → 100%。
- **必跑用例标记**（T05）：`tests/conftest.py` 的 `required(env)` 标记。被标记的用例在对应能力
  （offline / langgraph / patch / cdp）可用时被 skip → 整个会话失败。CI 各作业输出 JUnit XML，
  `scripts/skip-report.py` 按 job 汇总 skip 类别。
- **夜间扩展矩阵**（T04）：`.github/workflows/nightly.yml` 每天跑 Ubuntu 3.11/3.14 与 Windows 3.12
  的 LangGraph parity（PR 仍只跑 ubuntu 3.12，保留快速反馈）。
- **时间敏感测试读数**（T06，2026-12-22，Windows 本机，10 次重复）：对象是三个时间敏感
  文件 `tests/test_subscription.py`、`tests/test_provider_login.py`、`tests/test_cdp.py`
  （212 个用例、0 失败，单轮墙钟 34.6–46.7s）。复跑方式：
  `1..10 | % { python -m pytest tests/test_subscription.py tests/test_provider_login.py tests/test_cdp.py -q --junitxml="junit-$_.xml" }`，
  再按每个 testcase 的 `time` 汇总；分位数取排序样本的 nearest-rank
  （`index = round(q × (n−1))`，n=10 时 P95/P99 都等于最大值，只能当上界看）。
  最慢用例的均值 / P95 / P99：
  `test_cli_timeout_terminates_spawned_tree` 1.34 / 2.24 / 2.24s；
  `test_redirects_are_not_followed[302]` 1.13 / 1.52 / 1.52s；
  `test_default_factory_reports_unreachable_endpoint` 1.03 / 1.04 / 1.04s；
  `test_timeout_cleanup_is_bounded[list-child-already-exited]` 0.85 / 2.04 / 2.04s。
  残余等待都是「等子进程退出 / 端口就绪」的真实等待（已有就绪文件 + 有界轮询），未观察到抖动失败。

### 4.2 历史门禁读数（0.2.0，保留备查）

> 0.2.0 发布时的读数记录。**命令已废弃**：`minimal_demo` / `review_loop` 在 0.3.2 合并为
> `full_demo`（0.4 起为独立发行）。现行读数见 §4；本表只作历史对照，不要照抄命令。

| # | 命令（已废弃） | 读数 |
|---|---|---|
| 1 | `.venv/bin/pytest -q` | `115 passed` |
| 2 | `.venv/bin/ruff check .` | `All checks passed!` |
| 3 | `.venv/bin/python -m minimal_demo --home /tmp/lgc engine` | `{"engine": "langgraph"}`（当时已装 langgraph 1.3.4） |
| 4 | `run --engine minigraph --thread-id demo-minigraph --seed 42` | `awaiting_approval`；`work#1=0.639427` |
| 5 | `run --engine langgraph --thread-id demo-langgraph --seed 42` | 同 #4（终态、events 一致） |
| 6 | `run --fail` → `resume --recover` | exit 1（`failure.json` recoverable）→ `awaiting_approval` |
| 7 | `resume --reject` → `resume --approve` | `gate_rejections=1` → `done`；history 3 轮 |
| 8 | `python -m review_loop --home /tmp/rl run --thread-id r1` | `awaiting_approval`；`attempts=2`；自定义 app_dir `.review-loop` |
| 9 | `python -m review_loop resume r1 --approve` | `status=done` |
| 10 | Codex 对抗审查（T10/T11 diff） | 首轮 `adjust`（5 must_fix）→ 定向复核再 3 must_fix → 全部闭合 |
| 11 | `pytest -q --cov=loop_graph_core --cov-report=term`（0.3 线基线，2026-12-20） | `71%`（2704 stmts / 697 miss / 936 branch / 164 brpart；188 passed, 1 skipped） |
| 12 | `mypy src`（#34） | `Success: no issues found in 34 source files`（mypy 2.5.0；`--platform linux` / `darwin` 同读数） |

> 覆盖率口径（当时）：branch coverage，`source = ["loop_graph_core"]`，阈值 `fail_under = 70`。
> 基线 71%（0.3 线，2026-12-20）；无系统 `patch` 时 8 项跳过 → `63%`（180 passed, 9 skipped）。
> 类型检查口径（当时）：mypy 宽松起步，只查 `src/`。
环境（当时）：macOS（darwin），Python 3.14.6，pytest 9.2.0，ruff 0.17.8，langgraph 1.3.4。

## 5. 变更纪律

1. 任何契约变更（合并、校验、异常、退出码、JSON 字段、环境变量）必须先改本文件与 `01-requirements`。
2. 语义变更必须有 parity 测试与迁移说明。
3. 新增可选参数不得改变旧调用行为。
4. 文档与代码不一致时：代码为准，并立即修文档（文档缺陷按 bug 处理）。

## 6. 无人值守推进记录（2026-12-19）

> 小贤哥指令：全自动推进所有迭代，严重决策点先忽略，最后统一反馈。

| 事项 | 结果 |
|---|---|
| 框架发布 | `v0.1.0` tag + GitHub Release（wheel/sdist） |
| GDW 迁移收口 | v0.8 已推送；CI 改为公开仓安装 + 双引擎矩阵 |
| GDW CI 既有红 | 编码断言 `file -I` 在 runner 上全量失败（v0.7 起即红）；已加诊断并暴露 stderr，待下一轮 CI 读数 |
| BFL 迁移 | LLM 层与图装配均已合入 BFL main（`747a831`；`phase`→`mode` + GraphSpec/compile_graph，删除本地 minigraph，双引擎 190 tests OK，CI 9/9 绿）；工具链/runner 因上游并发开发推迟 |
| 口径决策 | T4「Runtime 不加 rng/llm」、T5「不做通用 verify」= 默认拍板，**待确认** → 2026-12-20 无人值守裁定：以 §3-B 定案为准（本节为早期记录，已由 §3-B 取代；有异议再改） |
| 原生能力 | interrupt / 并行 0.2 No-Go；checkpointer 不单独引入（`07-langgraph-native.md`）（0.4 更新：并行已 Go，见 D12 / ADR 15） |
| 包索引发布 | 阻塞：无索引凭据 |
| CI 硬化 | 两仓 action 升到 `checkout@v7` / `setup-python@v7` |

**BFL 图装配的待决问题**：BFL 用 `state["phase"]` 作为入口控制（fix/finalize/rework），
而本框架引擎把 `phase` 作为记账键（当前节点名）。迁移需二选一：BFL 改字段名，或框架支持
可配置记账键（`phase_key` / `events_key`）。这是 API 决策，留待统一确认。

