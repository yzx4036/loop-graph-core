# 贡献指南

> 先读：[usage](docs/usage.md)（安装与使用）、[MIGRATION](docs/MIGRATION.md)（版本变更与弃用流程）、
> [03-interfaces](docs/design/03-interfaces.md)（接口契约）。文档与代码不一致时以代码为准，并视为文档缺陷。

## 1. 开发环境

需要 Python >= 3.10（CI 矩阵：Ubuntu 与 Windows 覆盖 3.10 / 3.12 / 3.14，macOS 只跑 3.12；LangGraph 执行器要求 3.11+）。

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows：.venv\Scripts\Activate.ps1
pip install -e ".[dev]" -e examples/full_demo            # 开发基线 + 示例 CLI
# 可选：
pip install -e ".[dev,langgraph]" -e examples/full_demo  # 真正的 LangGraph 执行器（Python >= 3.11）
pip install -e ".[dev,cdp]" -e examples/full_demo        # CDP 调试客户端的 WebSocket 传输
```

运行时零依赖：不装任何第三方依赖也能跑（minigraph 引擎）。`full_demo` 是独立发行
（`loop-graph-full-demo`，仅仓库内安装、不发布到 PyPI），不随核心 wheel 分发；
不跑示例时可以不装（G17）。

## 2. 门禁（与 CI 一致）

提交前在本地跑与 `.github/workflows/ci.yml` 相同的命令（Windows 上 `.venv/bin/` 换成 `.venv\Scripts\`）：

| 检查 | 命令 | CI 作业 |
|---|---|---|
| 测试 | `pytest -q` | `test`（Ubuntu/Windows × py3.10/3.12/3.14；macOS 仅 3.12，共 7 个组合） |
| Lint | `ruff check .` | `lint` |
| 类型 | `mypy src`（只查框架源码，配置见 `[tool.mypy]`） | `lint` |
| API 文档可生成 | `python scripts/build-api-docs.py`（产物 `docs/api/` 不入库） | `lint` |
| demo 同步（D16） | `python scripts/check-demo-sync.py`（仅约束本框架仓） | `lint` |
| 覆盖率 | `python -m pytest -q --cov=loop_graph_core --cov-report=term-missing`（阈值 70，见 `[tool.coverage.report]`） | `coverage` |
| LangGraph parity | 见下方可复制命令 | `test-langgraph` |

未安装 LangGraph 时只跑 minigraph，parity 测试按能力跳过；无系统 `patch` 的环境会跳过补丁落地测试。

LangGraph 门禁（与 `test-langgraph` 作业等价，需 Python >= 3.11）：

```bash
pip install -e ".[dev,langgraph]" -e examples/full_demo
python -c "from loop_graph_core.graph import HAS_LANGGRAPH; assert HAS_LANGGRAPH, 'langgraph extra did not install'"
pytest -q
python -m full_demo --home /tmp/lgc-demo --engine langgraph session run --thread-id ci-lg --seed 42
python -m full_demo --home /tmp/lgc-demo --engine minigraph session run --thread-id ci-mini --seed 42
```

Windows 上把 `/tmp/lgc-demo` 换成 `$env:TEMP\lgc-demo`。

## 3. 提交规范

格式：`<type>: <中文描述>`，type 取 `feat` / `fix` / `docs` / `test` / `chore` / `refactor`。

| type | 用于 |
|---|---|
| `feat` | 新能力 |
| `fix` | 修 bug |
| `docs` | 文档 |
| `test` | 测试 |
| `chore` | 构建、依赖、杂务 |
| `refactor` | 不改行为的重构 |

```text
feat: 并行分支 BSP 执行（#38）
fix: provider_login 真正追加 auth list
docs: 迁移指南与弃用流程（#40）
```

一个提交一件事。语义变更（合并、校验、异常、退出码、JSON 字段、环境变量）必须带 parity 测试
与迁移说明（[MIGRATION](docs/MIGRATION.md)），并按 [design-freeze](docs/design/design-freeze.md) §5 先更新设计文档。

**demo 同步硬要求（D16）**：修改或新增框架公开能力时，必须同步更新 `examples/full_demo`
（或对应 demo）、补测试，并在 `examples/full_demo/DEMO_COVERAGE.json` 登记覆盖映射；
提交说明/验收汇报里附上 `python -m full_demo ...` 与测试的运行读数，作为验收证据。
`python scripts/check-demo-sync.py` 是同一门禁（CI `lint` 与发布 `verify` 均执行），缺 demo/测试
判 adjust/no-go。**门禁边界**：静态门禁自动拦截「新增公开模块未登记（精确文件路径集合比较，含包
`__init__.py`）」「demo 完整命令路径未注册」「`test_selector` 指向的 `def test_...` 不存在」；
**修改已有公开能力时的 demo/测试同步无法由静态清单自动检测 diff，由 main 验收 + Codex 对抗 +
`tests/test_full_demo.py` 总剧本覆盖元测试共同保证**，不要误以为门禁绿就等于已有能力已同步。
**该规则仅约束本仓库 `loop-graph-core` 的框架源码/示例改动；下游业务仓或独立新工程按需自行
决定，不受此门禁约束。**

## 4. 分支与三锻流程

从 `main` 切工作分支（`feature/<slug>` 或任务目录名），完成后合回 `main`。三锻分工：

1. **main（编排）**：拆票、写规格、验收、提交；
2. **coder**：按规格编码，不自作主张扩范围；
3. **Codex（对抗）或备援**：独立回审、对抗测试（不信任自述，按产物复核）；
4. **main 验收**：定向复审后合入。

入口：大改先开 issue 对齐口径；三锻任务记录见 `docs/.threeforge/tasks/`（下一节）。
自 `v0.7.0` 起禁止破坏性升级（[ADR 20](docs/design/20-compatibility-contract.md)；所有改动必须通过 `python scripts/check-compatibility.py` 基准门禁。

## 5. 任务目录约定

三锻任务记录在 `docs/.threeforge/tasks/`（详见该目录的 `README.md`）：

```text
docs/.threeforge/tasks/
├── TODO.md                          # 台账：进行中 / 待办 / 已完成
├── _template/                       # task.json / status.json / requirements.md
└── <YYYYMMDD>-v<version>-<slug>/     # 每次任务一个目录，如 20261221-v035-demo
```

- 新任务：复制 `_template/` → 按命名建目录 → `task.json` 填 `x-issues` → `TODO.md` 登记；
- 状态链：`pending → implementing → acceptance →（failed → rework 循环）→ accepted_pending_commit
  → committed_pending_report → completed`，另有 `blocked` / `dropped`；
- 收尾：`status.json` 置 `completed`，`TODO.md` 移入已完成区。

任务目录只放单次执行记录，不放长期知识；迭代排期见 `docs/design/05-milestones.md`。

## 6. 发布检查表（D04）

发布前逐项打勾，缺一不发：

| # | 项 | 要求 |
|---|---|---|
| 1 | SECURITY 支持范围 | [SECURITY.md](SECURITY.md) 的「支持版本」表覆盖本次版本（0.x：只维护最新 minor） |
| 2 | CHANGELOG | `CHANGELOG.md` 有本版本的 Added / Changed / Fixed / Deprecated 条目 |
| 3 | 迁移指南 | [MIGRATION](docs/MIGRATION.md) 写清破坏性 / 语义变更与下游要做什么 |
| 4 | 包版本 | 去掉开发线 `.devN`：`pyproject.toml` 与 `loop_graph_core.__version__` 改成正式号 |
| 5 | tag | `v<version>` 与版本号完全一致（release 作业会强制校验，不一致直接失败） |
| 6 | 产物 | release 在 tag 上构建 core wheel + sdist，并生成 SBOM / provenance（不发布示例包 `loop-graph-full-demo`） |
| 7 | 发布后安装验证 | 干净 venv 里从 PyPI 安装，跑 `python -c "import loop_graph_core; print(loop_graph_core.__version__)"`，再用完整 `pytest -q`（或 `pytest tests/test_interfaces_doc.py tests/test_session.py -q` 的冒烟子集）验证 |
| 8 | 发布后开发线 | 升到下一个 `X.Y.Z.dev0`（或按计划保持），`main` 不留在已发布的正式号上 |
| 9 | PyPI publisher 与仓库变量 | PyPI trusted publisher 已配置（Owner / Repository / Workflow `release.yml` / Environment `pypi`），仓库变量 `PYPI_TRUSTED_PUBLISHING=true`。**`publish` 作业被跳过 = 未完成发布**（只有构建产物），必须在 Actions 里看到 publish 成功 |

自动化部分见 `.github/workflows/release.yml`（版本一致性、`verify` 作业跑全部门禁、同版本重复发布默认失败）。
