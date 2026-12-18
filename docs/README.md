# 文档索引

> 本仓文档遵循三锻范式：产品 → 需求 → 图 → 接口 → 架构 → 里程碑 → 脚手架 → 定案；
> 另有使用手册、上游审计与提取记录。
> 判读口径：`0.x` 阶段 API 可调整；文档与代码不一致时以代码为准，并视为文档缺陷。

## 设计文档（`design/`）

| 文档 | 内容 | 读它的人 |
|---|---|---|
| [00-product](design/00-product.md) | 定位、用户、非目标、成功标准、三锻位置 | 所有人 |
| [01-requirements](design/01-requirements.md) | FR/NFR、可测判据、追踪矩阵 | 验收者、下游 |
| [02-graph](design/02-graph.md) | 图规格、state 语义、双引擎 parity、门禁/恢复、并发 | 框架/下游开发者 |
| [03-interfaces](design/03-interfaces.md) | Python API、CLI 契约、JSON 形状、环境变量 | 下游开发者 |
| [04-architecture](design/04-architecture.md) | 分层、模块表、依赖方向、并发/安全、测试策略 | 维护者 |
| [05-milestones](design/05-milestones.md) | M0/M1 完成读数；M2/M3 计划 | 项目负责人 |
| [06-scaffold-guide](design/06-scaffold-guide.md) | 下游从零启动（含可复制代码） | 下游开发者 |
| [07-langgraph-native](design/07-langgraph-native.md) | LangGraph 原生能力评估（checkpointer/interrupt/并行/流式） | 维护者 |
| [design-freeze](design/design-freeze.md) | 定案、已知差异、遗留项、门禁读数 | 所有人 |

## 其他

| 文档 | 内容 |
|---|---|
| [usage](usage.md) | 安装、demo、库用法、环境变量、排障 |
| [audit/upstream-audit](audit/upstream-audit.md) | bugfix-loop 与 game-design-workbench 全面审计与反哺矩阵 |
| [extraction-notes](extraction-notes.md) | 逐文件提取 / 适配记录（两轮） |
| [coding-result](coding-result.md) | 交付记录与真实验收读数 |
| [archive/](archive/README.md) | 0.0.1 的历史文档（已被本套取代） |

## 推荐阅读路径

- **第一次接触**：00-product → usage → demo。
- **要接下游**：00-product → 02-graph → 03-interfaces → 06-scaffold-guide。
- **要验收/审计**：01-requirements → design-freeze → coding-result → audit。
