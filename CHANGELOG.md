# Changelog

版本策略：`0.x` 阶段 API 可调整；语义变更必须有 parity 测试与迁移说明
（见 `docs/design/design-freeze.md` §5）。

## 0.10.0 - 2026-12-29

### Added

- 通用插件系统（#78）：`loop_graph_core.plugins.loader` 新增 `PluginLoader` 协议、`LoadedPlugin`、`PythonPluginLoader` / `DeclarativePluginLoader`、`default_loaders()` / `detect_loader()` / `detect_plugin_format()` / `loader_for_format()`；`PluginManager(home, loaders=[...])` 可按 loader 注册表分派格式；固化同目录唯一入口标记规则（`plugin.py` / `plugin.yaml` / `plugin.json`）；allowlist 增可选 `format` 字段且旧格式完全兼容。
- node_factory 迁移（#77）：Python 节点插件由 `PythonPluginLoader` 承载，成为通用插件系统的一等格式实现；公开 API / CLI / 错误码 / 热插拔 / 旧图语义保持兼容。
- 声明式节点插件（#76）：`loop_graph_core.plugins.declarative`，`plugin.yaml` / `plugin.json` + 可选模板文件；节点 kind `template` / `prompt` / `map` / `if`，不执行代码；与 Python 插件同级走完整生命周期；`examples/full_demo` 与 `DEMO_COVERAGE.json` 同步（D16）。
- 文档：新增 `docs/design/22-plugin-loader-declarative-adr.md`（通用插件加载与声明式插件 ADR）；`docs/plugins.md`、`docs/plugins-migration.md`、`docs/MIGRATION.md`（M35）同步。

### Fixed

- 插件加载与 allowlist 加固（Codex 对抗审查返工）：自定义直接入口文件遵守父目录唯一入口规则；无标记目录交给已注册自定义 loader，歧义 `VALIDATION` / 未认领 `NOT_FOUND`；`rolled_back` 身份纳入 `format`，修正 format 后重试成功；恢复 `detect_plugin_format` / `PythonPluginLoader.can_load` 对无标记目录的旧语义。
- 声明式插件安全加固：资源上限（manifest 256 KiB / 模板 1 MiB / 整包 8 MiB / 64 模板文件 / 256 节点 / 嵌套深度 32 / YAML 4096 物理行）失败关闭；no-follow + 同 fd 身份校验 + Windows reparse point 检查；`st_ino == 0` 失败关闭；JSON/YAML 重复 key 拒绝。

## 0.9.0 - 2026-12-26

### Added

- 文档手册：简化 README，新增 `docs/handbook/` 四册（用模块、开发插件、开发下游产品、下游产品插件）与下游产品最小模板 `docs/handbook/downstream-template/`。
- 文档完善（#74）：`docs/quickstart.md`、`docs/modules.md`、`docs/development.md`、`docs/plugins.md` 与索引补链。
- PPT 插件编排 demo（#75）：`full_demo ppt demo`（outline/slides/export 插件节点 + DAG + Markdown 产物 + 热插拔主题切换）。
- 测试矩阵（#73）：`docs/test-matrix.md` + 下游模板 smoke 测试；补充 `patch` 系统依赖与环境说明。

## 0.8.0 - 2026-12-26

### Added

- 插件系统 v1（#72）：`Plugin`/`PluginManager`/`NodeRegistry.snapshot()`，单扩展点 `node_factory`，默认禁用 + allowlist 权威哈希 + pinned bytes 校验；热插拔代际快照与 `state_version`/`SUPERSEDED` 仲裁，跨进程 `allowlist_lock`；CLI `python -m loop_graph_core.plugins`（init/inspect/validate/list/enable/disable/reload/status/test/watch，`--json` 与稳定 9 码）。
- 兼容契约 ADR 20：自 v0.7.0 起禁止破坏性升级；`scripts/check-compatibility.py` 双基线门禁（`baseline-v0.7.0.json` + `baseline-v0.8.0.json`）接入 CI/release。
- D16 demo 同步门禁（仅本框架仓）：`scripts/check-demo-sync.py` + `examples/full_demo/DEMO_COVERAGE.json` 精确模块覆盖与命令/selector 校验；`full_demo plugin demo`（热插拔演示）与总剧本同步。
- Codex 对抗证据：ADR 21 多轮收敛与插件实现终检 PASS（`docs/.threeforge/tasks/20261226-iter35-plugin/`）。

## 0.7.0 - 2026-12-26

### Added

- 性能基线与 benchmark（#45）：`benchmarks/bench.py`（微基准 + full_demo CLI help 宏基准，记录 engine / langgraph 可用性 / commit / 超时诊断）与 `benchmarks/baseline.json`。
- 持久化 schema 版本与兼容（#71）：`store.SCHEMA_VERSION=1`，state/failure/history/current/snapshot 落 v1 信封，兼容读取 v0 裸对象/裸历史；未知高版本、坏形状、损坏/无效 UTF-8 明确 `StoreError`；覆盖写前校验不替换未知目标；新增 `tests/test_persistence_schema.py`。
- 持久化演进/外部副作用 ADR 与故障演练（#54）：`docs/design/19-persistence-side-effects-adr.md`、`scripts/drill_side_effects.py` 与读数。
- full_demo 基线修复与新增能力覆盖（#70）：`tests/conftest.py` 自动发现 `src`/`examples`；`full_demo llm none`、`full_demo tenant demo`；文档补测试命令矩阵，本地全量不再有 `full_demo` 导入失败。
- Codex 对抗审计证据：`docs/.threeforge/tasks/20261225-codex-adversarial/`（迭代 28/29/30/31/34 初轮 + 复检，均闭环）。

### Fixed

- 迭代 28（#68）：`_normalize_provider` 统一 `load_config`/`chat_from_env`/`build_llm`；显式 `none`/`disabled` 优先于注入 chat；文档密钥边界与发布版本说明校正。
- 迭代 29（#69/#43）：托管网关上游模式拒绝公开/空白 demo token；JSON 递归脱敏（含 Unicode 转义与孤立 surrogate）；响应头白名单、stream 拒绝、未知方法 405；新增 `tests/test_managed_gateway.py`。
- 迭代 30（#44）：`tenant_id` 限制小写 ASCII 防止大小写不敏感文件系统别名共享；`repo_lock_dir` 与 `thread_dir` 共用 `_safe_app_dir_root` 防逃逸/防链。
- 迭代 34（#71）：v0/v1 信封判别收窄、写保护复用完整语义校验、`safe_path` 根路径异常统一。

## 0.6.1 - 2026-12-23

### Fixed

- 修复 v0.6.0 tag Release workflow 的 ruff 门禁失败：移除 `examples/managed_gateway/server.py` 中未启用规则的冗余 `noqa`，并合并 `tests/test_tenant_isolation.py` 的嵌套 `with`（SIM117）。

## 0.6.0 - 2026-12-23

### Added

- 分发/服务化（#69/#43）：新增托管网关 ADR（`docs/design/17-managed-gateway-adr.md`）与最小可跑示例 `examples/managed_gateway/`（stdlib `ThreadingHTTPServer`）。客户端仅持产品 token，供应商 key 仅服务端环境；支持 mock 模式与上游转发。
- 多租户隔离原语（#44）：新增 `validate_tenant_id` / `tenant_app_dir`（namespace 隔离，默认布局不变）与 `TenantIdError`；新增 ADR 18（`docs/design/18-multi-tenant-adr.md`）与隔离测试。

### Docs

- README/MIGRATION/docs 索引补充托管网关推荐拓扑与多租户隔离说明。

## 0.5.0 - 2026-12-23

### Added

- LLM：新增同级 provider `none`（显式禁用，本地不绑定 LLM/订阅）；支持别名 `disabled` 归一为 `none`。`load_config`/`build_llm`/`chat_from_env` 显式支持，`none` 不要求 API key；未启用时 `DisabledLLM`/`DisabledChatLLM` 快速失败并给出可操作错误（不静默回落 mock）。默认 provider 选择行为不变（#68）。
- 文档：补充三种部署模式说明（`none` 无 LLM；`openai-compatible` 指向本地模型/Ollama 本地无订阅；`openai-compatible`/自有网关由服务端托管，key 不下发客户端）。

## 0.4.2 - 2026-12-23

### Fixed

- release workflow：SBOM 不再作为 Release asset 上传（`upload-release-assets: false`）；修复 v0.4.1 tag 链路因 `contents: write` 缺口导致的 SBOM 上传失败，本版用于验证发布链全链路。
- 补丁漂移测试改为断言实际落地摘要；CI 控制台输出固定 UTF-8（减少 Windows 控制台编码噪音）。

### Docs

- 新增研发方向与变现预研文档（游戏/逆向/教师效率，含像素资产流水线方向细化）。

## 0.4.1 - 2026-12-23

### Fixed

- `scripts/build-api-docs.py` 去掉 shebang：git 无可执行位时 Linux 上 ruff 报 EXE001（v0.4.0 的 CI 与 Release verify 因此红）。

### Changed

- CodeQL Action v3 → v4（v3 于 2026-12 弃用）。

## 0.4.0 - 2026-12-23

### Added

- **并行分支**（#7 ADR 15 / #38 / #37 / #46）：`GraphSpec.parallel_edges`、BSP 超步执行、批次 reducer
  （同键按节点名升序）、无 reducer 并行多写拒绝、每超步 1 步预算、双引擎 parity；并行可达节点禁用条件边、
  复源歧义时恢复拒绝。
- **通用对外配置骨架**（#15）：`FrameworkConfig`（子类扩展、`extra` 兜底、`FIELD_PARSERS`）、相对/绝对
  路径解析；上下文检索支持多知识库根（`Match.root`）。
- **决策原语**（#42）：JEV 兼容的 `Question`（choice / noul / score）→ 概率 + 置信度，确定性启发式与
  LLM 后端，零依赖。
- **可观测性钩子**（#35）：`Observability` 协议、`Noop` 默认、`safe_*` 守卫；图/会话/存储/LLM/工具循环埋点。
- **统一异常层级**（#36）：`LoopGraphError` 根 + 配置/执行/协议/存储/外部服务分类标记（旧捕获语义不变）。
- **类型检查**（#34）：mypy 接入 CI。
- **文档与生态**（#39 / #40 / #41）：API 参考自动生成、`docs/MIGRATION.md`、CONTRIBUTING / SECURITY /
  CODE_OF_CONDUCT。
- **发布治理**（#50）：dependabot、CodeQL、SPDX SBOM + provenance attestation、示例独立发行
  （`loop-graph-full-demo`，仅仓库内安装）、wheel 干净环境冒烟、extras 安装矩阵。
- **质量补强**（#51）：模块级覆盖率下限 + fail-closed 门禁、CDP 专项作业、nightly 矩阵、skip 基线。

### Changed

- 开发线版本体系：`0.4.0.dev0` → 发布 `0.4.0`；发布门禁要求 tag == pyproject == `__version__` == 产物名，
  且拒绝 `.dev` 版本；release `verify` 继承全部门禁。
- `thread_id` 规则：拒绝 Windows 保留设备名（含上标形式）与结尾点/空格。
- 恢复语义：失败超步整步重放（`frontier_source`），旧检查点在源不唯一时拒绝恢复；
  `recoverable_phases` 缺省统一为不限制。
- 子进程环境 = `os.environ` + 覆盖项；CLI 兜底按平台命令行上限拒绝并提示 HTTP 通道。
- macOS CI 矩阵收窄为 py3.12（arm64 runner 容量）；dev 依赖钉版（ruff/pytest 系列等）。

### Fixed

- 并行 recover 源错选、`recover_count` 负数/谱系绕过、旧失败元数据被新失败继承。
- Windows 读句柄导致 `os.replace` 失败（有界重试）、线程锁两阶段超时预算。
- SSE / DAP / CDP / 登录捕获的摄取上限、`run_cmd` 错误模型、补丁回滚漂移检测、`api_key` repr/pickle 泄漏、
  诊断落盘只保留安全摘要。
- 接口文档与真实 API 的自动对账（14 模块 / 153 导入 / 签名校验）。

## 0.3.5 - 2026-12-21

### Added

- **通用对外配置骨架**（#15）：`loop_graph_core.config`
  - `FrameworkConfig`（frozen dataclass）：核心字段 + `extra` 兜底未识别字段 + 类级 `FIELD_PARSERS` 供下游子类扩展；
  - `from_mapping` / `to_mapping`：未知字段 `reject` / `collect`，相对路径按显式 `base_dir` 解析，子类字段经 `dataclasses.fields` 自动参与往返；
  - 首批字段 `knowledge_base_paths` 接入上下文检索；候选字段审计见 `docs/design/14-framework-config.md`。
- 上下文检索多知识库根：`search_files` / `DocIndex` 接受根序列，`Match.root` 标注来源（单根调用不变）。

### Changed

- `subscription` 的 HTTP 404 提示可操作化：附限长的 model ref 与排查命令（server 地址/版本、`/api/model` 列表）。

## 0.3.4 - 2026-12-21

### Added

- `full_demo subscription`：`status`（真实登录态，进总剧本）/ `live`（经本地 OpenCode server 真实生成）/
  `models`（列出 opencode-go 模型 id，不输出凭据）。

### Fixed

- **provider_login 登录检查**：`OpenCodeAuthBackend` 现在真的追加 `auth list`
  （此前实际启动交互式 `opencode` 并永久等待）；`_run_auth_list` 改用临时文件捕获
  stdout/stderr，孙进程继承管道句柄时不再挂住（超时仍有界清理进程树）。
- `full_demo` 的 DAP 超时演示去竞态：fake adapter 等客户端超时后用 Event 放行，不依赖时间差。

## 0.3.3 - 2026-12-21

### Added

- **OpenCode 订阅直连**（#30）：`loop_graph_core.subscription`
  - `OpenCodeServerLLM`（实现 `ChatLLM` 协议）：登录验证前置，经本地 OpenCode server 的
    `/api/experimental/generate/text` 生成，**不导出、不读取 key**；
  - `ModelRef`（`provider/id[#variant]` → `Model.Ref`），多 provider 通用；
  - HTTP 通道（urllib，禁用自动重定向）为主，`opencode api` CLI 兜底（拒绝批处理垫片）；
  - 状态映射：500–599 全瞬时、4xx 永久（含版本护栏提示）；响应摘要先脱敏再限长；
    CLI 超时复用进程树终止与有界回收。

## 0.3.2 - 2026-12-21

### Added

- **full_demo 单 demo**（#16/#17–#29）：合并 `minimal_demo` / `review_loop` 为一个 demo CLI，
  覆盖框架全部能力并跟随框架迭代：
  - `graph`：run / parity / engine / 失败快照；`store`：快照 / history / diff / rollback / 跨进程锁 / 体积守卫
  - `session`：run / resume（approve·reject·recover）/ gate / project / auto-approve
  - `dag`：validate / run / inspect / metadata / predicate / state / invalid
  - `agent`：工具循环（预算、截断归档、异常继续）
  - `debug`：DAP（fake adapter）/ CDP（fake transport）
  - `context`：多知识库根 / 片段 / 文档索引 / 逃逸拒绝
  - `monitor`：采样 / diff / 阈值判定
  - `llm`：mock / SSE 流式 / 错误分类与脱敏；`patch`：解析 / 预览 / apply / revert（逐字节往返）；
    `artifacts`：清单 / 导出；`provider`：多 provider fake backend 登录验证
  - `python -m full_demo demo` 一键总剧本
- `cdp` 可选 extra（`websocket-client`）。

### Changed

- 打包切换为 `full_demo`；`minimal_demo` / `review_loop` 删除（能力全部并入）。

### Fixed

- 补丁演示按目标换行生成 hunk：macOS 的 BSD patch 不再拒绝 CRLF。
- CDP 剩余预算钳制到名义超时：修 Windows CI 浮点断言抖动。

## 0.3.1 - 2026-12-20

### Docs

- 台账与文档同步：#5（GDW CI）复证已解决并关闭；BFL 收口记录（#3/#4 已关闭）。
- 无代码变更（框架代码与 0.3.0 相同）。

## 0.3.0 - 2026-12-20

### Added

- **provider 登录验证**（#1）：`loop_graph_core.provider_login` —— 只解析 `opencode auth list`
  三列表格、全程不读凭据；`LoginBackend` 协议支持多 provider 后端（`register_backend` /
  按调用覆盖）；归一化精确匹配（`opencode` ≠ `OpenCode Go`）；CLI 缺失 / 超时 / 非零退出降级为
  可操作说明；Windows `.cmd`/`.ps1` 垫片解析；超时终止进程树并有界回收管道。
- **per-task DAG 动态构图**（#8）：`DagSpec`/`DagNode`/`DagTransition`（JSON 往返、schema 版本、
  metadata 自由元数据）、`NodeRegistry`、`PredicateRegistry`、`build_graph`（required 门禁必须
  支配所有终止节点）、`dag_to_state`/`dag_from_state`；demo CLI `dag validate|run` 与三个示例 DAG。
- **工具调用循环原语**（#9）：`tool_loop` —— `Tool`/`ToolRegistry`/`ToolCallingLLM` 协议、
  `tool_loop_node`（步数/时间预算、截断+归档、工具异常继续）、`tool_history_reducer`。
- **DAP 客户端**（#10）：`debug.dap` —— Content-Length 帧、后台读线程、响应关联、事件队列、
  `wait=False`、可注入 process 与有界幂等 `close()`。
- **CDP 客户端**（#13）：`debug.cdp` —— transport 可注入，`websocket-client` 仅 `cdp` extra；
  同一连接串行、预算覆盖锁/建连/写/收。
- **上下文检索原语**（#11）：`context` —— `search_files`、`read_snippet`（目标行为中心、
  窗口外分块 NUL 扫描）、`DocIndex`、路径防逃逸。
- **采样与监控会话原语**（#12）：`monitor` —— `SamplingSession`、快照落盘、`diff_snapshots`、
  `judge` 阈值判定。

### Changed

- **覆盖率读数入 CI**（#2）：pytest-cov + coverage 作业；基线 71%（无 `patch` 环境 63%）。
- dev extra 钉 `ruff==0.17.8`（#14）：lint 可复现，不再随最新规则漂移。

### Fixed

- CI 编码守卫在 py3.10 上的假绿（#14）：`auth.json` 守卫覆盖 pathlib 读取路径。
- 共享脱敏 `redact` 加固：带引号 / JSON / 转义 / 未闭合的键值、独立凭据前缀、不透明长串遮蔽。

### Docs

- 设计文档 08–11（provider 登录、DAG+工具循环、调试协议、检索与监控）；
  05-milestones 0.3 队列与执行状态；design-freeze 门禁读数回填。

## 0.2.1 - 2026-12-19

### Fixed

- CLI 在非 UTF-8 控制台（Windows CI 的 cp1252）上输出中文时抛 `UnicodeEncodeError`：
  `emit_json` / `runtime_error` 现在先把 stdout/stderr 切到 UTF-8。
- 下游测试与 CLI 契约统一按 UTF-8 解码子进程输出。

## 0.2.0 - 2026-12-19

API 冻结版本（分层与弃用策略见 `design-freeze` §3-C）。

### Added

- **LLM 流式 transport**：`OpenAICompatLLM.stream()` / `AnthropicLLM.stream()` /
  `MockChatLLM.stream()`。SSE 按事件边界解析（多行 `data:`、注释心跳、CRLF、`[DONE]`）；
  **首个输出块之前可重试，首个块之后绝不重放请求**；非 SSE 响应整体产出一次。
- **读取上限与脱敏**：单次响应 16 MB 上限；上游错误文本经 `redact_secrets` 脱敏；
  新增 `loop_graph_core.redact` 共享模块。
- **第三下游示例** `examples/review_loop`：自定义 `app_dir`、reject 回环、无 LLM 依赖，
  证明框架可作为启动脚手架。
- `GraphSpec` 支持 `reducers`（含 TypedDict `Annotated` 提取）与 `allowed_keys` 未知键校验。

### Changed

- 流式与断流边界、读取上限、空事件等由 28 项 LLM 测试覆盖；全套 115 项。
- bugfix-loop 图装配迁移到 `GraphSpec` + `compile_graph`（`feature/graph-mode-field` 分支，
  入口控制字段 `phase` 改名 `mode`）。

## 0.1.1 - 2026-12-19

### Fixed

- 线程锁：锁目录的创建移入带竞态重试的加锁循环（`FileExistsError` 不再泄漏）；
  修复 Windows `msvcrt` 加锁前写占位字节导致文件指针错位、解锁抛 `PermissionError`。
- 测试：Windows 上锁文件无法删除的清理契约改为按平台断言。

### Added

- `docs/design/07-langgraph-native.md`：LangGraph 原生能力（checkpointer / interrupt /
  并行 / 流式）实测评估。
- `docs/design/05-milestones.md`：迭代 1–6 的重排队列与执行状态。

### Changed

- CI：action 升级到 `actions/checkout@v7` / `actions/setup-python@v7`。

## 0.1.0 - 2026-12-18

### Added

- **双引擎图框架**：`GraphSpec` 单一真源；LangGraph 适配器（单通道 + 语义包装器）
  与零依赖 minigraph；`LOOP_ENGINE` 强制切换，未安装时明确降级。
- **state 语义**：reducer 合并（含 TypedDict `Annotated` 提取）、未知键/枚举/上限校验、
  `phase`/`events` 记账、失败现场（`exc.state`）。
- **线程存储**：原子写、256 KB 体积守卫、跨进程锁、工件事务、快照 / diff / compare / rollback。
- **会话编排**：run / resume（approve / reject / recover）、失败快照、自动审批、结果投影。
- **LLM 接入**：结构化协议 + mock + 真实 transport（OpenAI 兼容 / Anthropic）、
  错误分类与重试、`.env`、环境变量前缀参数化。
- **补丁工具链**：unified diff 解析、`-p1` 路径守卫、隔离沙箱、备份清单与安全回滚。
- **产物清单 / 导出**、**确定性 AST 守卫 / 交互 fake**。
- **最小 demo**（`examples/minimal_demo`）与三锻文档全套（产品→需求→图→接口→架构→
  里程碑→脚手架→定案）+ 使用手册 + 上游双仓审计。
