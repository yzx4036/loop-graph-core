# Changelog

版本策略：`0.x` 阶段 API 可调整；语义变更必须有 parity 测试与迁移说明
（见 `docs/design/design-freeze.md` §5）。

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
