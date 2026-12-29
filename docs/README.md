# 文档索引

> 本仓文档遵循三锻范式：产品 → 需求 → 图 → 接口 → 架构 → 里程碑 → 脚手架 → 定案；
> 另有使用手册、上游审计与提取记录。
> 判读口径：`0.x` 阶段 API 可调整；文档与代码不一致时以代码为准，并视为文档缺陷。

## 版本状态

| 项 | 值 |
|---|---|
| 开发线版本 | `0.11.0.dev0`（`pyproject.toml` 与 `loop_graph_core.__version__`） |
| 最近发布 | `v0.10.0`（git tag；PyPI 发布尚未启用） |
| 文档适用版本 | 各文档开头声明的版本为准；未声明时指开发线 |
| 发布规则 | 开发线带 `.devN` 不发布；tag 只打正式号，release 强制 tag = pyproject = `__version__` = 构建文件名 |
| 发布流程 | 见 [CONTRIBUTING](../CONTRIBUTING.md) 的「发布检查表」与 [MIGRATION](MIGRATION.md) |

## 设计文档（`design/`）

| 文档 | 内容 | 读它的人 |
|---|---|---|
| [00-product](design/00-product.md) | 定位、用户、非目标、成功标准、三锻位置 | 所有人 |
| [01-requirements](design/01-requirements.md) | FR/NFR、可测判据、追踪矩阵 | 验收者、下游 |
| [02-graph](design/02-graph.md) | 图规格、state 语义、双引擎 parity、门禁/恢复、并发 | 框架/下游开发者 |
| [03-interfaces](design/03-interfaces.md) | Python API、CLI 契约、JSON 形状、环境变量、数据分类 | 下游开发者 |
| [04-architecture](design/04-architecture.md) | 分层、模块表、依赖方向、并发/安全、测试策略 | 维护者 |
| [05-milestones](design/05-milestones.md) | 里程碑与出口读数 | 项目负责人 |
| [06-scaffold-guide](design/06-scaffold-guide.md) | 下游从零启动（含可复制代码） | 下游开发者 |
| [07-langgraph-native](design/07-langgraph-native.md) | LangGraph 原生能力评估（checkpointer/interrupt/并行/流式） | 维护者 |
| [08-provider-login](design/08-provider-login.md) | provider 登录探测与后端 | 维护者 |
| [09-dag-and-tool-loop](design/09-dag-and-tool-loop.md) | per-task DAG 与工具循环 | 框架开发者 |
| [10-debug-protocol](design/10-debug-protocol.md) | DAP / CDP 调试协议 | 框架开发者 |
| [11-retrieval-and-monitoring](design/11-retrieval-and-monitoring.md) | 上下文检索与指标采样 | 框架开发者 |
| [12-full-demo](design/12-full-demo.md) | 示例 CLI `full_demo` 的总装 | 下游开发者 |
| [13-subscription-direct](design/13-subscription-direct.md) | 订阅直连 provider（HTTP / CLI 兜底） | 维护者 |
| [14-framework-config](design/14-framework-config.md) | 框架配置（环境变量、显式校验） | 下游开发者 |
| [15-native-parallel-adr](design/15-native-parallel-adr.md) | 原生能力 ADR：并行 Go / interrupt·checkpointer No-Go、并行契约 | 维护者 |
| [16-decision](design/16-decision.md) | 决策原语（题型、启发式 / LLM 判定） | 下游开发者 |
| [17-managed-gateway-adr](design/17-managed-gateway-adr.md) | 免订阅托管网关 ADR（产品网关、信任边界、#43/#44 演进） | 维护者 |
| [18-multi-tenant-adr](design/18-multi-tenant-adr.md) | 多租户与用户隔离 ADR（命名空间隔离原语、信任模型、#44） | 维护者 |
| [20-compatibility-contract](design/20-compatibility-contract.md) | 自 v0.7.0 起兼容升级契约（禁止破坏性升级、API 基准与门禁） | 维护者 |
| [19-persistence-side-effects-adr](design/19-persistence-side-effects-adr.md) | 持久化格式演进 + 外部副作用语义 ADR（兼容矩阵/故障演练，#54） | 维护者 |
| [21-plugin-system-adr](design/21-plugin-system-adr.md) | 插件系统与热插拔 ADR（`node_factory`扩展点、allowlist、代际快照、CLI错误码，#72） | 维护者 |
| [22-plugin-loader-declarative-adr](design/22-plugin-loader-declarative-adr.md) | 通用插件加载与声明式插件 ADR（`PluginLoader` 注册表、唯一入口规则、资源上限、安全检查，#78/#77/#76） | 维护者、插件作者 |
| [design-freeze](design/design-freeze.md) | 定案、已知差异、遗留项、门禁读数 | 所有人 |

## 其他

| 文档 | 内容 |
|---|---|
| [handbook](handbook/README.md) | 零基础循序渐进手册（术语 + 4 册：用模块/写插件/做下游产品/下游产品插件） |
| [quickstart](quickstart.md) | 从 0 到跑通（安装、最小 run/resume、双引擎、full_demo 常用命令） |
| [usage](usage.md) | 安装、demo、调用方式、已知限制 |
| [modules](modules.md) | 模块地图（职责、关键 API/入口、示例、相关测试/ADR） |
| [development](development.md) | 开发流程、门禁命令、D16 规则、ADR 20 兼容契约 |
| [plugins](plugins.md) | 插件开发与热插拔（声明、allowlist/hash、CLI、错误码） |
| [plugins-migration](plugins-migration.md) | 插件层兼容迁移与下游 AI 会话接入指南（#78/#77/#76） |
| [test-matrix](test-matrix.md) | 测试矩阵、门禁命令与关键回归证据（#73） |
| [MIGRATION](MIGRATION.md) | 版本迁移指引、发布流程、兼容承诺 |
| [api/](api/) | pdoc 生成的 API 参考（`scripts/build-api-docs.py`，目录未入库） |
| [audit/upstream-audit](audit/upstream-audit.md) | bugfix-loop 与 game-design-workbench 全量源码审阅与反哺清单 |
| [extraction-notes](extraction-notes.md) | 零件提取 / 完成记录（履历） |
| [coding-result](coding-result.md) | 编码记录（首实现里程碑） |
| [archive/](archive/README.md) | 0.0.1 起的历史文档（已被上列提取替代） |

## 推荐阅读路径

- **第一次接触**：00-product → quickstart → usage → demo。
- **要接下游**：00-product → 02-graph → 03-interfaces → 06-scaffold-guide。
- **要验收/审计**：01-requirements → design-freeze → coding-result → audit。
