# Changelog

版本策略：`0.x` 阶段 API 可调整；语义变更必须有 parity 测试与迁移说明
（见 `docs/design/design-freeze.md` §5）。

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
