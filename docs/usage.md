# 使用手册：loop-graph-core

> 面向使用者的最短路径：安装 → 跑 demo → 在代码里用 → 接下游。
> 设计与契约细节见 [design/](design/00-product.md)；两仓审计见 [audit/upstream-audit.md](audit/upstream-audit.md)。

## 1. 安装

**核心包 `loop-graph-core`**（框架本体，运行时零依赖）：

**现在（PyPI 尚未启用）**：从 git tag 或 GitHub Release 附件安装：

```bash
pip install "git+https://github.com/yzx4036/loop-graph-core@v0.7.0"  # 固定 tag；按需替换版本
pip install "loop-graph-core[langgraph] @ git+https://github.com/yzx4036/loop-graph-core@v0.7.0"  # 可选：LangGraph 执行器
# 或：下载 Release 的 wheel / sdist 后 pip install <文件>
```

**PyPI 启用后**：

```bash
pip install loop-graph-core              # 零依赖基线
pip install "loop-graph-core[langgraph]" # 可选：真正的 LangGraph 执行器
```

启用条件（由项目所有者一次性操作）：PyPI 侧为项目 `loop-graph-core` 配置 trusted publisher（Owner `yzx4036`、Repository `loop-graph-core`、Workflow `release.yml`、Environment `pypi`），并把本仓 Actions 变量 `PYPI_TRUSTED_PUBLISHING` 置 `true`；之后推 `v*` tag 即由 `release.yml` 经 OIDC 发布，不保存 API token。

**示例 CLI `full_demo`**（可选：想跑下文 demo 命令才需要）：它是独立发行
`loop-graph-full-demo`，**只在仓库内安装，不发布到 PyPI**：

```bash
pip install -e path/to/loop-graph-core/examples/full_demo   # 核心包需已安装（或同一命令一起装）
# 安装后：python -m full_demo --help   或   full-demo --help
```

仓库内开发（一步装好核心 + 示例）：

```bash
cd /path/to/loop-graph-core
python3 -m venv .venv
source .venv/bin/activate          # Windows：.venv\Scripts\Activate.ps1

pip install -e ".[dev]" -e examples/full_demo            # 零依赖基线 + 示例
pip install -e ".[dev,langgraph]" -e examples/full_demo  # 可选：真正的 LangGraph 执行器
```

> 下文命令统一写 `.venv/bin/python`；Windows 上换成 `.venv\Scripts\python`（或先激活虚拟环境后用 `python`）。

不装任何第三方运行时依赖也能跑（minigraph 引擎）。

## 2. 跑 demo

`full_demo` 是一个包、一个 CLI、多种用法形态：`session`（entry → work → gate 的
可恢复可人审会话）、`review`（内容评审循环）、`dag`（JSON 规格编译执行）。
`run` 停在人审门禁，`resume` 继续/驳回/恢复。

```bash
# 引擎：装了 LangGraph 就是 langgraph
.venv/bin/python -m full_demo graph engine

# 会话：跑一次，停在门禁（awaiting_approval，exit 0）
.venv/bin/python -m full_demo --home /tmp/lgc session run --thread-id demo-1 --seed 42

# 强制零依赖引擎
.venv/bin/python -m full_demo --engine minigraph --home /tmp/lgc session run --thread-id demo-mini --seed 42

# 人审：通过 / 驳回
.venv/bin/python -m full_demo --home /tmp/lgc session resume demo-1 --approve
.venv/bin/python -m full_demo --home /tmp/lgc session resume demo-1 --reject "证据不足"

# 制造失败 → 失败快照 → 恢复（entry 会清掉故障开关）
.venv/bin/python -m full_demo --home /tmp/lgc-fail session run --thread-id demo-2 --fail   # exit 1
.venv/bin/python -m full_demo --home /tmp/lgc-fail session resume demo-2 --recover

# 查看线程 / 快照历史
.venv/bin/python -m full_demo --home /tmp/lgc session inspect demo-1
.venv/bin/python -m full_demo --home /tmp/lgc session inspect demo-1 --history
```

内容评审循环（与 session 共用同一个 `.full-demo` 线程目录）：

```bash
.venv/bin/python -m full_demo --home /tmp/rl review run --thread-id r1 --topic 架构评审
.venv/bin/python -m full_demo --home /tmp/rl review resume r1 --approve
.venv/bin/python -m full_demo --home /tmp/rl review inspect r1 --history
```

per-task DAG（示例规格在 `examples/full_demo/dags/`）：

```bash
.venv/bin/python -m full_demo dag validate --spec examples/full_demo/dags/happy_path.json
.venv/bin/python -m full_demo --home /tmp/dag dag run --spec examples/full_demo/dags/fix_path.json --thread-id dag-1
.venv/bin/python -m full_demo --home /tmp/dag dag inspect dag-1 --history
```

provider 登录示例使用离线 fake 后端，不读取凭据，也不启动 OpenCode 子进程：

```bash
.venv/bin/python -m full_demo provider list
.venv/bin/python -m full_demo provider status opencode-go   # 命中 OpenCode Go（stored）
.venv/bin/python -m full_demo provider status opencode      # 精确匹配不命中，logged_in=false
.venv/bin/python -m full_demo provider require opencode-go  # exit 0
.venv/bin/python -m full_demo provider require opencode     # 预期 exit 1，提示 opencode auth login
```

### OpenCode Go 订阅验证

先在已登录 OpenCode 的环境里检查登录态，并取得本地服务地址：

```bash
opencode service status
.venv/bin/python -m full_demo subscription status
```

`subscription status` 执行真实的 `opencode auth list`，只输出 `opencode-go` 的结构化登录状态，不读取凭据。服务地址按 `opencode service status` 的结果设置；认证头由本地服务注册文件中的用户名和密码自行构造为 `Basic <base64(username:password)>`。不要把密码或完整认证头贴到日志或文档中。

```bash
# 将值替换为本机服务地址及自行构造的完整 Authorization 头
export LOOP_OPENCODE_SERVER_URL="http://127.0.0.1:4096"
export LOOP_OPENCODE_AUTH="Basic <base64(username:password)>"

.venv/bin/python -m full_demo subscription models
.venv/bin/python -m full_demo subscription live \
  --model opencode-go/<model-id> --prompt "用一句话介绍自己"
```

PowerShell 可用 `$env:LOOP_OPENCODE_SERVER_URL=...` 和 `$env:LOOP_OPENCODE_AUTH=...` 设置变量。`models` 仅列出 `opencode-go` 模型 id；`live` 执行一次真实生成，可能消耗订阅额度。缺少地址或认证头时命令会提示先运行 `opencode service status`。

一键运行所有已实现能力（包含预期失败路径，成功时总 exit 0）：

```bash
.venv/bin/python -m full_demo demo                 # 每次使用独立临时 home，可反复运行
.venv/bin/python -m full_demo --home /tmp/full-demo demo
```

显式指定 `--home` 时会持久化线程；使用相同固定 thread id 再跑 `demo` 会在首个
`session run` 处以 exit 1 终止，不覆盖原线程。只有不指定 `--home` 时才使用临时目录。

线程目录：`<home>/.full-demo/threads/<thread_id>/`
（`state.json`、`gate.json`、`entry.json`、`failure.json`、业务产物、`iterations/`、`.tmp/`）。
框架缺省 app_dir 是 `.loop-graph-core`；demo 的所有子命令统一用 `.full-demo`。

## 3. 在代码里用

### 3.1 组图并执行

```python
from pathlib import Path

from loop_graph_core.clock import SystemClock
from loop_graph_core.graph import END, GraphSpec, compile_graph, recursion_limit

def start(state):
    return {"count": 0}

def bump(state):
    return {"count": state["count"] + 1}

def route(state):
    return "bump" if state["count"] < 3 else END

spec = GraphSpec(
    entry="start",
    nodes={"start": start, "bump": bump},
    edges={"start": "bump"},
    conditional_edges={"bump": route},
)
compiled = compile_graph(spec, max_steps=recursion_limit(3, 3))
final = compiled.invoke({"thread_id": "t1"})
print(compiled.engine, final["count"], final["events"])
```

### 3.2 会话（线程、门禁、失败、快照）

```python
from loop_graph_core.session import run_thread, resume_thread, inspect_thread

final = run_thread(
    spec, {"thread_id": "t1", "entry_mode": "run"},
    home=Path("/tmp/lgc"), thread_id="t1", clock=SystemClock(), max_steps=44,
)
# 人审
resume_thread(spec, "t1", home=Path("/tmp/lgc"), clock=SystemClock(),
               decision="approve", max_steps=44)
# 恢复
resume_thread(spec, "t1", home=Path("/tmp/lgc"), clock=SystemClock(),
               decision="recover", max_steps=44, recoverable_phases=("bump",))
print(inspect_thread(Path("/tmp/lgc"), "t1", history=True))
```

### 3.3 state 校验与 reducer

```python
import operator
from typing import Annotated, TypedDict

from loop_graph_core.graph import extract_reducers, schema_keys

class MyState(TypedDict, total=False):
    status: str
    events: list[str]
    log: Annotated[list[str], operator.add]

reducers = extract_reducers(MyState)   # {"log": operator.add}
allowed = schema_keys(MyState)        # {"status", "events", "log"}
compiled = compile_graph(
    spec, max_steps=44, allowed_keys=allowed, reducers=reducers,
    enums={"status": ("running", "done")}, limits={"events": 50},
)
```

### 3.4 产物清单

```python
from loop_graph_core.artifacts import collect_artifacts, export_artifacts, write_manifest

directory = Path("/tmp/lgc/.loop-graph-core/threads/t1")
write_manifest(directory, collect_artifacts(directory))   # 提交点
export_artifacts(directory, Path("/tmp/lgc-export"))
```

### 3.5 补丁安全落地

```python
from loop_graph_core.store import repo_lock_dir, thread_lock
from loop_graph_core.toolkit import apply_patch, revert_patch

with thread_lock(directory), thread_lock(repo_lock_dir(Path("/tmp/lgc"), repo)):
    apply_patch(patch_text, repo, backup_root=directory / "backup",
                declared_files=["src/x.py"], dry_run=True)          # 预览
    apply_patch(patch_text, repo, backup_root=directory / "backup",
                declared_files=["src/x.py"], dry_run=False, allow_write=True)
    # revert_patch(repo, backup_root=directory / "backup", dry_run=False, allow_write=True)
```

### 3.6 LLM

```python
import os
from loop_graph_core.llm import MockLLM, build_llm, complete_structured, load_config

# 离线 mock
llm = MockLLM({"review": {"default": {"verdict": "pass"}}})

# 真实 provider（无 key 时仍默认 mock）
llm = build_llm(load_config(os.environ))

result = complete_structured(llm, "review", {"draft": "..."}, validate=my_validator)

# 流式（transport 层）：SSE 逐块产出；非 SSE 响应整体产出一次
for chunk in llm.stream(system, user):
    ...
```

### 3.7 插件 CLI（ADR 21 §7）

入口 `python -m loop_graph_core.plugins <cmd>`，是**磁盘 allowlist 控制面**：只写
`<home>/.loop-graph-core/plugins.json`，不替换运行中宿主的内存代际；宿主需调用
`PluginManager.sync_from_disk()` 或 `manager.watch()` 后生效。

```bash
# 生成最小骨架（可加 --manifest 生成 plugin.toml）→ 静态检查（不执行代码）
python -m loop_graph_core.plugins init echo-plugin --path ./echo-plugin
python -m loop_graph_core.plugins inspect ./echo-plugin --json

# 动态校验（执行插件顶层代码，不写 allowlist）→ 显式启用 → 只读状态
python -m loop_graph_core.plugins validate ./echo-plugin --json
python -m loop_graph_core.plugins enable echo-plugin --path ./echo-plugin --home /tmp/lgc --json
python -m loop_graph_core.plugins status echo-plugin --home /tmp/lgc --json

# 发现候选 + allowlist / 漂移标记（不执行代码）；停用 / 漂移后重新固化
python -m loop_graph_core.plugins list --home /tmp/lgc --json
python -m loop_graph_core.plugins disable echo-plugin --home /tmp/lgc --json
python -m loop_graph_core.plugins reload echo-plugin --refresh --home /tmp/lgc --json

# 临时隔离 home 下走 enable→compose_registry→build_graph→compile_graph→invoke
python -m loop_graph_core.plugins test echo-plugin --home /tmp/lgc --state '{"text": "hello"}' --json

# 磁盘观察（不执行插件代码）：输出 NDJSON 事件，正常 done(ok:true) 退出 0
python -m loop_graph_core.plugins watch --interval 1 --duration 5 --home /tmp/lgc
```

`--json` 是全局参数（子命令前后均可）：单次命令成功/错误都在 stdout 输出恰好一个
JSON 对象、stderr 为空；错误对象形状为
`{"ok": false, "command": "...", "plugin": "...", "error": {"code", "message", "details"}}`，
`code` 取 `USAGE / PATH_ESCAPE / INTEGRITY / API_VERSION / VALIDATION / NOT_FOUND /
DISABLED / RELOAD_FAILED / SUPERSEDED`（根因优先）。退出码始终 0/1；唯一例外是
`watch`，它无论是否 `--json` 都输出 NDJSON 事件流（参数越界仍按单次命令规则）。

## 4. 环境变量

| 变量 | 缺省 | 作用 |
|---|---|---|
| `LOOP_ENGINE` | 自动 | `minigraph` / `langgraph` |
| `LOOP_THREAD_LOCK_TIMEOUT` | `10` | 线程锁超时（秒） |
| `LOOP_LLM_PROVIDER` | 有 key 时 openai-compatible，否则 mock | LLM provider |
| `LOOP_LLM_BASE_URL` / `LOOP_LLM_API_KEY` / `LOOP_LLM_MODEL` | — | LLM 连接 |
| `LOOP_LLM_TIMEOUT` / `LOOP_LLM_MAX_RETRIES` | `120` / `2` | 超时与瞬时错误重试 |
| `LOOP_PLUGIN_PATHS` | — | 插件 CLI `list` / `watch` 的额外发现根（`os.pathsep` 分隔目录，只发现不启用） |

## 5. 开发自检

```bash
.venv/bin/pytest -q
.venv/bin/ruff check .
.venv/bin/python scripts/build-api-docs.py   # 生成 API 参考到 docs/api/（需 dev 依赖 pdoc；生成物不入库）
```

API 参考由 `src/loop_graph_core/**` 的 docstring 经 pdoc 自动生成，是
[design/03-interfaces.md](design/03-interfaces.md) 手写契约的补充而非替代：手写文档保留为设计真源，
自动页面用于逐模块核对签名与说明；两者不一致时以源码为准，并回头修手写文档。

## 6. 排障

| 现象 | 原因 / 处理 |
|---|---|
| `LockTimeoutError` | 另一个进程/线程持有同一线程锁；等它结束或调 `LOOP_THREAD_LOCK_TIMEOUT` |
| `StateTooLargeError` | state 超过 256 KB；大产物落盘，state 存路径/摘要 |
| `GraphSpecError` | 图引用不完整或同一节点双出边；按报错修正 |
| `RecursionLimitError` | 环超出预算；调大 N/G 或检查死循环 |
| `RuntimeError: langgraph 未安装` | 安装 `[langgraph]` extra 或 `LOOP_ENGINE=minigraph` |
| `RecoverRefusedError` | 失败不可恢复、recover 次数超限或目标 phase 不在白名单 |
| `ThreadConflictError` | 线程已存在；换 thread_id 或 `resume` |
| `cannot apply patch` | 非 git 树缺系统 `patch`；按提示安装 |

## 7. 文档地图

```text
docs/
├── usage.md                  # 本文
├── design/                   # 产品→需求→图→接口→架构→里程碑→脚手架→定案
├── audit/upstream-audit.md   # bugfix-loop / game-design-workbench 全面审计
├── extraction-notes.md       # 逐文件提取记录
├── coding-result.md          # 交付记录与验收读数
└── archive/                  # 0.0.1 的历史文档（已被本套取代）
```
