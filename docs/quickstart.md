# 快速上手

> 从 0 到跑通 `loop-graph-core` 的最小路径。接口细节见 [usage.md](usage.md)，设计约束见 [design/](design/00-product.md)。

## 1. 环境与安装

要求 Python >= 3.10。仓库内开发时建议使用虚拟环境。

```powershell
cd E:\_Proj\LangGraphProj\loop-graph-core
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -e ".[dev]" -e examples/full_demo
```

```bash
# macOS / Linux
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]" -e examples/full_demo
```

可选 extra：

```powershell
pip install -e ".[dev,langgraph]" -e examples/full_demo  # LangGraph 执行器，Python >= 3.11
pip install -e ".[dev,cdp]" -e examples/full_demo        # CDP WebSocket 传输（websocket-client）
```

说明：

- `full_demo` 是独立示例包（`loop-graph-full-demo`，源码在 `examples/full_demo/`），不在 core wheel 内；需要演示时单独安装。
- 未安装 `langgraph` 时，图执行自动走内建 `minigraph`，不影响核心功能。
- PyPI 尚未启用时，可按 tag 从 GitHub 安装：`pip install "git+https://github.com/yzx4036/loop-graph-core@v0.7.0"`（替换为实际版本）。

## 2. 最小 run / resume

`full_demo` 是可运行的参考 CLI。下面命令在仓库根目录执行（已激活虚拟环境）。

```powershell
# 查看帮助
python -m full_demo --help

# 新建线程并运行到门控（awaiting_approval，exit 0）
python -m full_demo --home $env:TEMP\lgc session run --thread-id demo-1 --seed 42

# 人工批准，继续执行
python -m full_demo --home $env:TEMP\lgc session resume demo-1 --approve

# 查看线程状态与迭代历史
python -m full_demo --home $env:TEMP\lgc session inspect demo-1 --history
```

关键语义：

- `session run` 停在门控时返回 exit 0，stdout 输出一条 JSON。
- `session resume --approve|--reject|--recover` 用于门控决策或失败恢复。
- `--home` 指定运行数据根目录；线程数据落在 `<home>/.full-demo/threads/<thread_id>/`（`full_demo` 使用 `.full-demo` 作为 app_dir）。

## 3. 双引擎（minigraph / LangGraph）

```powershell
# 查看自动选择结果（装了 langgraph 通常为 langgraph，否则 minigraph）
python -m full_demo graph engine

# 强制使用 minigraph
python -m full_demo --engine minigraph --home $env:TEMP\lgc session run --thread-id demo-mini --seed 42

# 强制使用 langgraph（需安装 .[langgraph]）
python -m full_demo --engine langgraph --home $env:TEMP\lgc session run --thread-id demo-lg --seed 42
```

也可通过环境变量强制：`LOOP_ENGINE=minigraph` 或 `LOOP_ENGINE=langgraph`（非法值或强制 langgraph 但未安装会明确报错）。

## 4. full_demo 常用命令

全局参数 `--home` / `--engine` 放在子命令前面。

```powershell
# 一键跑通全能力演示（不传 --home 时使用临时目录，不污染本地线程）
python -m full_demo demo

# Session：门控 / 拒绝 / 自动批准 / 失败恢复
python -m full_demo --home $env:TEMP\lgc session run --thread-id demo-1 --seed 42
python -m full_demo --home $env:TEMP\lgc session gate demo-1
python -m full_demo --home $env:TEMP\lgc session resume demo-1 --reject "证据不足"
python -m full_demo --home $env:TEMP\lgc session auto-approve --thread-id demo-auto --seed 42
python -m full_demo --home $env:TEMP\lgc-fail session run --thread-id demo-fail --seed 42 --fail
python -m full_demo --home $env:TEMP\lgc-fail session resume demo-fail --recover

# Review 循环
python -m full_demo --home $env:TEMP\rl review run --thread-id r1 --topic "架构评审"
python -m full_demo --home $env:TEMP\rl review resume r1 --approve

# DAG（示例 spec 在 examples/full_demo/dags/）
python -m full_demo dag validate --spec examples/full_demo/dags/happy_path.json
python -m full_demo --home $env:TEMP\dag dag run --spec examples/full_demo/dags/fix_path.json --thread-id dag-1
python -m full_demo --home $env:TEMP\dag dag inspect dag-1 --history

# Store / Graph / Agent / Debug / Context / Monitor / LLM / Patch / Artifacts / Tenant / Plugin
python -m full_demo --home $env:TEMP\lgc store history demo-1
python -m full_demo graph parity --seed 42
python -m full_demo agent run
python -m full_demo debug dap
python -m full_demo context search "fake" --root docs/design --root examples/full_demo
python -m full_demo monitor run --pattern stable --samples 4 --interval 0.5
python -m full_demo llm mock
python -m full_demo patch run
python -m full_demo artifacts demo
python -m full_demo --home $env:TEMP\lgc-tenant tenant demo
python -m full_demo plugin demo
```

更多命令与参数以 `python -m full_demo <command> --help` 为准。

## 5. 常见故障

| 现象 | 原因 / 处理 |
|---|---|
| `RuntimeError: LOOP_ENGINE=langgraph 但 langgraph 未安装` | 安装 `.[langgraph]`（Python >= 3.11），或改用 `--engine minigraph` / 不设置 `LOOP_ENGINE`。 |
| `LockTimeoutError` | 同一线程被其他进程/线程占用；等待占用结束或调大 `LOOP_THREAD_LOCK_TIMEOUT`（秒，默认 10）。 |
| `ThreadConflictError` / 线程目录已存在且非空 | 换一个 `--thread-id`，或对已有线程使用 `session resume` / `session inspect`。 |
| `RecoverRefusedError` | 失败不可恢复、recover 次数超限或目标 phase 不在允许集合；先 `session inspect` / 查看 `failure.json`。 |
| `StateTooLargeError` | state 超过 256 KB；把大内容落盘为 artifact，state 只保留路径/摘要。 |
| `cannot apply patch` / 缺系统 `patch` | 安装系统 `patch` 工具：Linux `apt/yum install patch`；macOS 通常自带；Windows 推荐安装 Git for Windows（自带 `patch.exe`，确保在 PATH）。本机缺 `patch` 时，补丁相关测试会失败/skip，不代表框架逻辑错误。 |
| `python -m full_demo` 找不到 | 未安装示例包；执行 `pip install -e examples/full_demo`（或仓库内设置 `PYTHONPATH=src;examples` 临时运行）。 |
| stdout 不是 JSON / 看到编码异常 | 框架 CLI 成功时 stdout 只输出一条 JSON；错误原因在 stderr。Windows 终端请使用 UTF-8（PowerShell 可先执行 `chcp 65001`）。 |

## 6. 下一步

- [usage.md](usage.md)：完整使用手册（store / gate / patch / LLM / plugin CLI 等）。
- [modules.md](modules.md)：模块地图与关键 API。
- [development.md](development.md)：开发与门禁流程。
- [plugins.md](plugins.md)：插件开发与热插拔。
