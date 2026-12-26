# loop-graph-core

LangGraph 优先、零依赖可降级的 **Python 迭代图框架**：
把一次长流程迭代（生成 → 验证 → 评审 → 修订 → 人审门禁 → 恢复）跑成
**可恢复、可人审、可版本化**的图，并给下游留下可直接复用的线程存储、
会话编排、LLM 接入、产物清单与补丁工具链。

从 `bugfix-loop` 与 `game-design-workbench` 两个下游业务仓提取、审计并反哺而来；
两者全量审计见 [docs/audit/upstream-audit.md](docs/audit/upstream-audit.md)。

## 能做什么

- **双引擎**：装了 LangGraph 默认用它；未安装自动降级零依赖 minigraph。两引擎由 parity 测试锁定
  （trace、终态、异常类型、失败现场、reducer、逐步校验）。
- **线程即状态**：原子写、体积守卫、跨进程锁、迭代快照 / diff / compare / rollback。
- **多租户隔离原语**：`tenant_app_dir` 把租户映射成隔离命名空间（`<app_dir>/tenants/<tenant_id>`），
  线程 / 锁 / 产物自动隔离；校验见 `validate_tenant_id`（见 [多租户 ADR](docs/design/18-multi-tenant-adr.md)）。
- **会话编排**：run / resume（approve / reject / recover）、失败快照、自动审批、结果投影。
- **LLM 接入**：结构化协议 + mock + 真实 transport（OpenAI 兼容 / Anthropic）+ `none`（显式禁用）；
  三种部署模式：`none` 无 LLM；`openai-compatible` 指向本地模型 / Ollama（本地无订阅）；
  `openai-compatible` / 自有网关（把 core 运行在服务端并指向网关或官方端点时，供应商 key
  可只留在服务端、不下发用户端；这是部署方式，不是 provider 保证。推荐大众产品：
  `openai-compatible` 指向自有网关，见 [托管网关 ADR](docs/design/17-managed-gateway-adr.md)）。
  错误分类与重试、流式输出。
- **补丁工具链**：unified diff 解析、`-p1` 路径守卫、隔离沙箱、备份清单与安全回滚。
- **测试基座**：确定性 AST 守卫、交互 fake。

## 安装

**现在（PyPI 尚未启用）**：从 git tag 或 GitHub Release 附件安装：

```bash
pip install "git+https://github.com/yzx4036/loop-graph-core@v0.7.0"  # 固定 tag；按需替换版本
pip install "loop-graph-core[langgraph] @ git+https://github.com/yzx4036/loop-graph-core@v0.7.0"  # 可选：LangGraph 执行器
# 或：下载 Release 的 wheel / sdist 后 pip install <文件>
```

仓库内开发：

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows：.venv\Scripts\Activate.ps1
pip install -e ".[dev]" -e examples/full_demo  # 零依赖基线 + 示例 CLI（独立发行）
pip install -e ".[dev,langgraph]" -e examples/full_demo  # 可选：真正的 LangGraph 执行器
```

`full_demo` 是**独立发行**（`loop-graph-full-demo`，源码在 `examples/full_demo/`），
不在核心 `loop-graph-core` wheel 里，**只在仓库内安装、不发布到 PyPI**：只想用框架就不装它；
要跑示例时单独安装（`pip install -e examples/full_demo`，安装后可用 `python -m full_demo`
或 `full-demo`）。

**PyPI 启用后**（前置：PyPI 侧配好 trusted publisher，且仓库变量 `PYPI_TRUSTED_PUBLISHING=true`）：

```bash
pip install loop-graph-core              # 零依赖基线
pip install "loop-graph-core[langgraph]" # 可选：真正的 LangGraph 执行器
```

## 快速开始

```bash
.venv/bin/python -m full_demo --home /tmp/lgc session run --thread-id demo-1 --seed 42
.venv/bin/python -m full_demo --home /tmp/lgc session resume demo-1 --approve
.venv/bin/python -m full_demo --home /tmp/lgc session inspect demo-1 --history
.venv/bin/python -m full_demo --home /tmp/lgc graph engine
```

`run` 停在人审门禁（`awaiting_approval`，exit 0）；`resume` 继续/驳回/恢复。
强制零依赖引擎：`--engine minigraph`。`python -m full_demo --help` 查看全部子命令。

## 开发自检

```bash
.venv/bin/ruff check .   # All checks passed

# 本地全量测试（二选一）
pip install -e ".[dev]" -e ./examples/full_demo && python -m pytest -q   # 与 CI/release 同口径
python -m pytest -q                                                      # 未装示例包也可：tests/conftest.py 自动加入 src/ 与 examples/
```

未装 langgraph 时 parity 用例显式 skip（见 O2 口径）；16 条 full_demo 导入失败已由
`tests/conftest.py` 的仓库路径引导消除（示例见 [examples/full_demo/README.md](examples/full_demo/README.md)）。

## 文档

| 文档 | 内容 |
|---|---|
| [docs/README.md](docs/README.md) | 文档索引与推荐阅读路径 |
| [design/00-product](docs/design/00-product.md) | 定位、用户、非目标、成功标准 |
| [design/01-requirements](docs/design/01-requirements.md) | FR/NFR 与可测判据 |
| [design/02-graph](docs/design/02-graph.md) | 图、state、双引擎 parity、门禁/恢复 |
| [design/03-interfaces](docs/design/03-interfaces.md) | Python API / CLI / JSON 契约 |
| [design/18-multi-tenant-adr](docs/design/18-multi-tenant-adr.md) | 多租户隔离 ADR（#44，命名空间隔离与信任模型） |
| [MIGRATION](docs/MIGRATION.md) | 版本迁移指南与弃用流程 |
| [design/04-architecture](docs/design/04-architecture.md) | 分层、模块、依赖、测试 |
| [design/06-scaffold-guide](docs/design/06-scaffold-guide.md) | 下游从零启动 |
| [quickstart](docs/quickstart.md) | 快速上手 |
| [usage](docs/usage.md) | 使用手册 |
| [modules](docs/modules.md) | 模块地图 |
| [development](docs/development.md) | 开发指南 |
| [plugins](docs/plugins.md) | 插件开发 |
| [audit/upstream-audit](docs/audit/upstream-audit.md) | 两仓审计与反哺矩阵 |
| [design-freeze](docs/design/design-freeze.md) | 定案、差异、遗留项、读数 |

## 状态

当前已发布 **v0.7.0**；`0.8` 是未发布的开发线。
见 [MIGRATION](docs/MIGRATION.md)）。
`0.2.0` 是历史上的 API 冻结里程碑（稳定 / 实验分层，见 [design-freeze](docs/design/design-freeze.md) §3-C）；
自 `v0.7.0` 起执行兼容升级契约（[ADR 20](docs/design/20-compatibility-contract.md)）：只做向后兼容升级，禁止破坏性变更；下游迁移与 CI 矩阵见 [05-milestones](docs/design/05-milestones.md)。

## 贡献

欢迎 issue 与 PR：开发环境、门禁与提交规范见 [CONTRIBUTING](CONTRIBUTING.md)；安全问题请按 [SECURITY](SECURITY.md) 私下报告（不要公开 exploit）；社区行为准则见 [CODE_OF_CONDUCT](CODE_OF_CONDUCT.md)。

## 许可

[MIT](LICENSE) © 2026 E_Ye
