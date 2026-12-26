# 开发指南

> 面向本仓库贡献者。用户向使用说明见 [usage.md](usage.md) / [quickstart.md](quickstart.md)。

## 1. 目录结构

```text
loop-graph-core/
  src/loop_graph_core/      # 框架源码（发布包）
    graph/                  # 图规格/编译/双引擎/DAG
    plugins/                # 插件系统与 CLI
    toolkit/                # 进程/仓库/补丁工具
    debug/                  # DAP/CDP 客户端
    ...                     # session/store/llm/context/monitor 等模块
  tests/                    # pytest 测试
  examples/
    full_demo/              # 独立示例 CLI（loop-graph-full-demo，不进 core wheel）
    managed_gateway/        # 托管网关示例
  docs/                     # 设计、审计、使用、迁移文档
  scripts/                  # CI/发布/校验脚本
  .github/workflows/        # ci / release
```

## 2. 环境准备

要求 Python >= 3.10（CI 覆盖 Ubuntu/Windows 的 3.10/3.12/3.14，macOS 3.12）。LangGraph 执行器需要 Python >= 3.11。

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]" -e examples/full_demo
# 可选：LangGraph parity / 执行器
pip install -e ".[dev,langgraph]" -e examples/full_demo
```

```bash
# macOS / Linux
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]" -e examples/full_demo
```

说明：未安装 `langgraph` 时，minigraph 仍可工作，LangGraph parity 测试会按依赖跳过；`full_demo` 为可选示例包，开发/CI 需要时一起安装。

系统依赖说明：`toolkit` 补丁能力依赖系统 `patch` 命令（Linux/macOS 通常自带；Windows 需 Git for Windows/MSYS2 并加入 PATH）。本机缺少 `patch` 时，补丁相关测试会失败或按条件跳过，属环境问题而非代码回归；CI 环境已提供该依赖。

## 3. 本地门禁（与 CI 对齐）

提交前至少在本地跑通与改动相关的门禁；PR/发布前按 CI 同款命令全跑。

```powershell
# 测试
python -m pytest -q

# Lint
ruff check .

# 类型检查（只查 src，配置见 [tool.mypy]）
mypy src

# API 文档生成检查（输出到 docs/api/，目录已 gitignore）
python scripts/build-api-docs.py

# demo 同步门禁（D16）
python scripts/check-demo-sync.py

# 兼容契约门禁（ADR 20）
python scripts/check-compatibility.py

# 覆盖率（CI 下限见 pyproject [tool.coverage.report]，当前 fail_under=70）
python -m pytest -q --cov=loop_graph_core --cov-report=term-missing
```

LangGraph parity（与 `test-langgraph` job 对齐，Python >= 3.11）：

```powershell
pip install -e ".[dev,langgraph]" -e examples/full_demo
python -c "from loop_graph_core.graph import HAS_LANGGRAPH; assert HAS_LANGGRAPH, 'langgraph extra did not install'"
python -m pytest -q
python -m full_demo --home $env:TEMP\lgc-demo --engine langgraph session run --thread-id ci-lg --seed 42
python -m full_demo --home $env:TEMP\lgc-demo --engine minigraph session run --thread-id ci-mini --seed 42
```

## 4. D16 demo 同步规则（范围说明）

D16 规则：**仅约束本框架仓 `loop-graph-core`，不影响下游仓。**

含义与执行方式：

- 当修改本仓库的框架能力/公共行为时，需要同步更新 `examples/full_demo` 对应演示与测试，并维护 `examples/full_demo/DEMO_COVERAGE.json` 覆盖清单。
- `python scripts/check-demo-sync.py` 会静态校验：`src/loop_graph_core` 顶层模块覆盖登记、demo 命令与 handler 存在、测试选择器存在等。
- 该门禁在 CI `lint` 与 release `verify` 中执行。
- 该规则只约束本仓库的源码/示例/文档协同，不要求任何下游业务仓库采用同样的 demo 或目录结构。

## 5. ADR 20 兼容契约

`v0.7.0` 起执行兼容契约（见 [design/20-compatibility-contract.md](design/20-compatibility-contract.md)）：

- 禁止破坏性改名/删公开 API；已有 JSON 字段只增不删不改语义。
- CLI 退出码保持 `0/1` 契约；新增字段必须向后兼容。
- 变更前后运行 `python scripts/check-compatibility.py`；涉及迁移说明时同步更新 [MIGRATION.md](MIGRATION.md)。

## 6. 提交流程

分支与提交：

- 从 `main` 拉分支（如 `feature/<slug>`），完成后合回 `main`。
- 提交格式：`<type>: <中文描述>`，type 取 `feat` / `fix` / `docs` / `test` / `chore` / `refactor`。
- 一个提交一个主题；行为/契约变化要补测试与文档。

PR/验收前检查：

- 本地门禁通过（至少 pytest/ruff/mypy/compat/demo-sync）。
- 改了公共行为时同步 `docs/`、`examples/full_demo/`、测试与 `DEMO_COVERAGE.json`。
- 如涉及发布/破坏性风险，补充 `CHANGELOG.md` / `MIGRATION.md`。

## 7. 三锻流程（简述）

本仓库默认协作方式可概括为“三锻”：

1. **main 规划/验收**：明确需求、边界、验收命令与提交。
2. **coder 编码**：按任务落地实现与测试，不扩散范围。
3. **Codex 对抗审查/补强**：挑战假设、补边界测试、审查风险；main 汇总并收口。

涉及框架行为变更时，demo/测试同步不能只靠静态清单；需要 main 判定 + 对抗审查 + `tests/test_full_demo.py` / 相关测试共同验证（仍受 D16 规则约束，且 D16 仅约束本框架仓 `loop-graph-core`）。

## 8. 发布相关（维护者）

发布前后清单以 [CONTRIBUTING.md](../CONTRIBUTING.md) 为准；关键点包括版本号一致（tag / `pyproject.toml` / `loop_graph_core.__version__` / CHANGELOG）、release workflow 验证、PyPI trusted publisher 条件满足。
