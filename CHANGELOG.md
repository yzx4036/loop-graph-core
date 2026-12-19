# Changelog

版本策略：`0.x` 阶段 API 可调整；语义变更必须有 parity 测试与迁移说明
（见 `docs/design/design-freeze.md` §5）。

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
