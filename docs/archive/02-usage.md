# loop-graph-core 使用文档

> 适用于 0.0.1（demo）。API 在 0.1.0 前可能调整。

## 1. 安装

```bash
cd ~/_Proj/_LangGraphProj/loop-graph-core
python3 -m venv .venv
# POSIX
source .venv/bin/activate
# Windows PowerShell：.venv\Scripts\Activate.ps1
# Windows cmd：.venv\Scripts\activate.bat

pip install -e ".[dev]"
```

运行时零依赖（Python ≥3.10 标准库）；dev extra 只有 pytest / jsonschema / ruff。

## 2. 跑最小 demo

demo 是一个 entry → work → gate 的小图：`run` 停在人审门禁，`resume` 继续或驳回。

```bash
# 跑一次：停在门禁（awaiting_approval，exit 0）
.venv/bin/python -m minimal_demo --home /tmp/lgc-home run --thread-id demo-1 --seed 42

# 人审通过：done
.venv/bin/python -m minimal_demo --home /tmp/lgc-home resume demo-1 --approve

# 驳回：回 work 重跑，gate_rejections + 1
.venv/bin/python -m minimal_demo --home /tmp/lgc-home resume demo-1 --reject "数值太陡"

# 查看线程与迭代快照
.venv/bin/python -m minimal_demo --home /tmp/lgc-home inspect demo-1 --history
```

同一 `--seed` 两次运行结果一致（注入的 `seeded_rng` + `FixedClock`/`SystemClock`）。

## 3. 接入自己的项目

### 3.1 定义 state 与规则

框架不定义业务键。用普通 dict 或 TypedDict，自带上限/枚举：

```python
LIMITS = {"events": 50, "issues": 20}
ENUMS = {"status": ("running", "awaiting_approval", "done", "failed")}
state = {"entry_mode": "run", "status": "running", "thread_id": "demo-1"}
```

### 3.2 写节点

节点签名 `(state, *, runtime, ...业务依赖)`，只返回 partial dict：

```python
def work(state, *, runtime, rng):
    return {"counter": state.get("counter", 0) + rng.randint(1, 6)}
```

`Runtime` 提供 `home`（线程根）、`clock`（确定性时间）、`interaction`（读输入/写提示的唯一通道）。

### 3.3 组图

```python
from loop_graph_core.graph.spec import END, GraphSpec

spec = GraphSpec(
    entry="entry",
    nodes={"entry": entry_fn, "work": work_fn, "gate": gate_fn, "finalize": finalize_fn},
    edges={"gate": END, "finalize": END},
    conditional_edges={"entry": route_entry},
)
```

`GraphSpec` 构造期就拒绝：entry 不存在、边指向未知节点、同一节点两种出边、节点名用了保留哨兵 `END`。

### 3.4 执行与预算

```python
from loop_graph_core.graph.minigraph_engine import run_graph
from loop_graph_core.graph.spec import recursion_limit

final = run_graph(spec, state, max_steps=recursion_limit(3, 3), limits=LIMITS, enums=ENUMS)
```

`recursion_limit(N, G)` 是框架提供的预算工具（默认形态 44，上限 122）。超步数抛 `RecursionLimitError`。
引擎每一步维护 `phase` 与 `events`（环形截断），并在合并后调用 `validate_state`。

### 3.5 持久化与锁

```python
from loop_graph_core.store import save_state, thread_dir, thread_lock

with thread_lock(thread_dir(home, "demo-1")):
    save_state(thread_dir(home, "demo-1"), final)
```

线程布局：`<home>/.loop-graph-core/threads/<thread_id>/`（下游可传自己的 `app_dir`）。
`save_state` 原子写；超过 256KB 直接失败；同一线程并发由文件锁串行化。

### 3.6 门禁与 resume

```python
from loop_graph_core.gate import entry_node, gate_node

def entry_fn(state):
    return entry_node(state, runtime, recoverable_phases=("work", "gate"))

def gate_fn(state):
    return gate_node(state, runtime)   # 写 gate.json，置 awaiting_approval，随后 END
```

人审在新进程里 `resume`：注入 `entry_mode=approve|reject|recover` 后再 invoke。
`entry_node` 负责回写 `gate.json`、注入修订来源、校验 recover phase 白名单与 `recover_count`。

### 3.7 CLI 工具箱

```python
from loop_graph_core.cli import emit_json, runtime_error, thread_id_arg

parser.add_argument("--thread-id", type=thread_id_arg)
emit_json({"status": "done"})          # stdout 单个 JSON
return runtime_error("线程不存在")      # stderr + exit 1，stdout 为空
```

### 3.8 LLM 接入

```python
from loop_graph_core.llm import MockLLM, complete_structured, load_config, build_llm

config = load_config(os.environ)       # 无 key 默认 mock
llm = build_llm(config, mock_responses={"review": {"default": {...}}})
result = complete_structured(llm, "review", request, validate_review, case_id="default")
```

`complete_structured` 校验失败时带上错误重问一次，仍失败抛 `NodeOutputError`（由调用方计数/升级）。

## 4. 状态目录

```text
<home>/.loop-graph-core/threads/<thread_id>/
├── state.json              # 最新检查点
├── entry.json  gate.json   # 门禁与入口审计；失败时 failure.json
├── <业务产物>.json/.md
├── iterations/             # history.json、current.json、<n>/state.json、<n>/diff.json
└── .tmp/                   # 工件事务暂存（失败现场保留）
```

只写 home 下线程目录；路径守卫拒绝 `../`、绝对路径与符号链接逃逸。

## 5. 退出码与判读

| 退出码 | 含义 |
|---|---|
| 0 | 已执行到终态或 `awaiting_approval`（含业务失败 `failed/escalated`） |
| 1 | 运行错误（参数错、线程不存在、锁超时、未实现档等），stdout 为空，原因写 stderr |

- `awaiting_approval` 不是失败：用 `resume` 继续。
- `verdict=adjust` 不是否决。
- 框架不判断业务好坏。

## 6. 常见问题

| 现象 | 原因 / 处理 |
|---|---|
| `LockTimeoutError` | 另一个进程持有同一线程锁；等它结束或调 `GDW_THREAD_LOCK_TIMEOUT` |
| `StateTooLargeError` | state 超过 256KB；把大产物落盘，state 只存路径/摘要 |
| `GraphSpecError` | 图引用不完整或同一节点双出边；按报错修正 |
| `RecursionLimitError` | 图的环超过预算；调大 N/G 或检查死循环 |
| 线程已存在冲突 | 换新 `thread_id` 或对旧线程 `resume --recover` |
