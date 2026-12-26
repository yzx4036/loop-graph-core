# 开发指南

> 写给想改这个仓库的人。第一次贡献不用全懂，跟着下面 5 步做即可。
> 只想用框架？看 [handbook/README.md](handbook/README.md) 或 [quickstart.md](quickstart.md)。

## 你要先知道的 3 件事

1. **这是一个 Python 库**：核心代码在 `src/loop_graph_core/`，示例 CLI 在 `examples/full_demo/`。
2. **改完要跑门禁**：测试、类型、lint、兼容性、demo 同步都要过。
3. **从 v0.7.0 起不允许破坏性升级**（ADR 20）：只能加新东西，不能删旧接口或改旧行为。

## 第一次开发：跟着做 5 步

### 第 1 步：准备环境

要求 Python >= 3.10（LangGraph 执行器需要 Python >= 3.11）。

```bash
python -m venv .venv
# Windows: .venv\Scripts\Activate.ps1
# macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]" -e examples/full_demo
```

缺少系统 `patch` 命令时，补丁相关测试可能失败或跳过（Linux/macOS 通常自带，Windows 可装 Git for Windows）。这是环境问题，不是代码回归。

### 第 2 步：先跑一次 demo

```bash
python -m full_demo --home /tmp/lgc session run --thread-id demo-1 --seed 42
python -m full_demo --home /tmp/lgc session resume demo-1 --approve
python -m full_demo plugin demo
python -m full_demo ppt demo
```

Windows PowerShell 把 `/tmp/lgc` 换成 `$env:TEMP\lgc`。

### 第 3 步：改代码前先跑门禁

```bash
python -m pytest -q
python -m ruff check .
python -m mypy src
python scripts/check-compatibility.py
python scripts/check-demo-sync.py
```

| 命令 | 它检查什么 |
|---|---|
| `pytest -q` | 全部测试是否通过 |
| `ruff check .` | 代码风格/常见错误 |
| `mypy src` | 类型检查（只查 `src/`） |
| `check-compatibility.py` | 有没有破坏 v0.7.0/v0.8.0 的公共 API |
| `check-demo-sync.py` | 新增/修改的功能有没有同步到 demo 与测试清单（只约束本仓） |

### 第 4 步：找到要改的地方

| 你想改什么 | 去哪里 |
|---|---|
| 图执行、state、节点 | `src/loop_graph_core/graph/` |
| 保存、恢复、线程 | `src/loop_graph_core/store.py`、`session.py` |
| 人工门禁 | `src/loop_graph_core/gate.py` |
| LLM 接入 | `src/loop_graph_core/llm.py` |
| 插件 | `src/loop_graph_core/plugins/` |
| 示例 CLI | `examples/full_demo/commands/` |
| 测试 | `tests/` |

改完代码后：
1. 补测试（放 `tests/`，尽量写反例）
2. 如果改了框架公开能力，同步更新 `examples/full_demo` 和 `examples/full_demo/DEMO_COVERAGE.json`
3. 再跑一遍第 3 步的门禁

### 第 5 步：提交

```bash
git switch -c feature/your-change
git add <你的文件>
git commit -m "feat: 你的改动（#issue号）"
```

提交信息格式：`<type>: <中文说明>`，type 用 `feat` / `fix` / `docs` / `test` / `chore` / `refactor`。

## 两条硬规则

### 规则 1：兼容升级（ADR 20）

- 不删公共 API、不改函数签名里的必填/默认值、不改 JSON 字段含义。
- 要加不兼容的新语义？新增并行入口，旧入口继续可用。
- 改了公共 API 就同步跑 `python scripts/check-compatibility.py`；需要时更新 `docs/MIGRATION.md`。

### 规则 2：功能改动同步 demo（D16）

- 修改或新增框架公开能力时，同步更新 `examples/full_demo` 与测试，并在 `DEMO_COVERAGE.json` 登记。
- `python scripts/check-demo-sync.py` 会在 CI 与 release 验证。
- **这条规则只约束本框架仓 `loop-graph-core`，不影响下游业务仓。**

## 三锻协作

仓库默认的协作方式：

1. **main 规划/验收**：明确需求、边界、验收标准
2. **coder 实现**：写代码和测试
3. **Codex 对抗审查**：找漏洞/边界，main 裁决并让它闭环

小改动可以简化，但公共 API、安全、持久化和插件相关改动必须过对抗审查。

## 发版（维护者）

- 版本号在 `pyproject.toml` 与 `src/loop_graph_core/__init__.py` 保持一致。
- 版本号更新 + `CHANGELOG.md` 写段 -> 提交 -> 打 tag -> push -> 建 Release。
- `release.yml` 会重跑测试与 lint；PyPI 自动发布需要先配好 trusted publisher（#31）。
