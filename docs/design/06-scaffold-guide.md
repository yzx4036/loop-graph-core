# 06 脚手架指南：用 loop-graph-core 起一个下游项目
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 目标：不复制框架代码，从零搭一个「可恢复、可人审、可版本化」的迭代型应用。
> 本指南以一个最小的 `review-loop` 为例（生成 → 评审 → 门禁 → 收尾）。
> 全部片段只依赖本框架的公开 API（[03-interfaces](03-interfaces.md)）。

## 1. 项目骨架

```text
my-loop-app/
├── pyproject.toml
├── src/my_loop_app/
│   ├── __init__.py
│   ├── state.py        # state schema + 校验表 + reducer
│   ├── nodes.py        # 业务节点（entry/gate 来自框架）
│   ├── graph.py        # GraphSpec 组装
│   ├── llm.py          # 业务提示词 + mock 夹具（可选）
│   └── cli.py          # argparse + session 接线
└── tests/
```

```toml
[project]
name = "my-loop-app"
requires-python = ">=3.10"
dependencies = ["loop-graph-core"]

[project.optional-dependencies]
langgraph = ["loop-graph-core[langgraph]"]
dev = ["pytest", "ruff"]
```

`pip install -e ".[dev,langgraph]"`：装了 langgraph 就默认用它，否则自动降级 minigraph。

## 2. 定义 state（schema 就是契约）

```python
# src/my_loop_app/state.py
import operator
from typing import Annotated, TypedDict

from loop_graph_core.graph import extract_reducers, schema_keys


class AppState(TypedDict, total=False):
    # --- 框架协议键（entry/gate/session 会读写） ---
    thread_id: str
    entry_mode: str          # run / approve / reject / recover
    status: str              # running / awaiting_approval / done / failed
    phase: str               # 引擎维护
    events: list[str]        # 引擎维护（环形截断）
    recover_phase: str       # session 在 recover 时注入
    gate_reason: str
    gate_decision: str       # none / approved / rejected
    gate_note: str
    revision_source: str     # review / gate

    # --- 业务键 ---
    seed: int
    attempts: int
    max_attempts: int
    draft: str
    verdict: str             # pass / warn / fail
    findings: Annotated[list[str], operator.add]   # 追加型
    report: str


#: 列表上限（只写你需要限制的键）。
LIMITS = {"events": 50, "findings": 20}
#: 枚举取值。
ENUMS = {
    "status": ("running", "awaiting_approval", "done", "failed"),
    "entry_mode": ("run", "approve", "reject", "recover"),
    "gate_decision": ("none", "approved", "rejected"),
    "verdict": ("pass", "warn", "fail"),
}
#: 合法键 = schema 声明的键；未知键一律失败。
ALLOWED_KEYS = schema_keys(AppState)
#: 从 Annotated 提取 reducer（findings 是追加）。
REDUCERS = extract_reducers(AppState)
```

要点：

- `phase` / `events` 必须在 `ALLOWED_KEYS` 里（引擎要写），但节点**不得返回**它们。
- state 只放小对象：大产物落线程目录，state 存路径/摘要（256 KB 硬上限）。

## 3. 写节点

```python
# src/my_loop_app/nodes.py
from collections.abc import Mapping
from functools import partial
from typing import Any

from loop_graph_core.gate import entry_node, gate_node, write_json
from loop_graph_core.runtime import Runtime
from loop_graph_core.store import staged_artifacts, thread_dir

#: recover 允许回到的 phase（下游白名单）。
RECOVERABLE_PHASES = ("generate", "review")


def entry(state: Mapping[str, Any], *, runtime: Runtime) -> dict[str, Any]:
    """框架 entry 四入口 + 业务计数。"""
    update = entry_node(state, runtime, recoverable_phases=RECOVERABLE_PHASES)
    if state.get("entry_mode") == "reject" and update.get("status") == "awaiting_approval":
        update["attempts"] = int(state.get("attempts", 0)) + 1
    return update


def generate(state: Mapping[str, Any], *, runtime: Runtime, llm) -> dict[str, Any]:
    directory = thread_dir(runtime.home, state["thread_id"])
    draft = llm.complete("generate", {"topic": state.get("topic", "")})["draft"]
    with staged_artifacts(directory, "generate") as staging:
        write_json(staging / "draft.json", {"draft": draft})
    return {"draft": draft, "attempts": int(state.get("attempts", 0)) + 1,
            "findings": ["generated"]}


def review(state: Mapping[str, Any], *, runtime: Runtime, llm) -> dict[str, Any]:
    verdict = llm.complete("review", {"draft": state.get("draft", "")})["verdict"]
    return {"verdict": verdict, "findings": [f"review={verdict}"]}


def finalize(state: Mapping[str, Any], *, runtime: Runtime) -> dict[str, Any]:
    return {"status": "done", "report": "approved"}


def route_entry(state: Mapping[str, Any]) -> str:
    """四入口分流。"""
    from loop_graph_core.graph import END

    if state.get("status") == "failed":
        return END
    mode = state.get("entry_mode", "run")
    if mode == "run":
        return "generate"
    if mode == "approve":
        return "finalize" if state.get("status") == "awaiting_approval" else END
    if mode == "reject":
        return "generate" if state.get("status") == "awaiting_approval" else END
    if mode == "recover":
        target = state.get("recover_phase")
        return target if target in RECOVERABLE_PHASES else END
    return END


def route_after_review(state: Mapping[str, Any]) -> str:
    from loop_graph_core.graph import END

    if state.get("verdict") == "pass":
        return "gate"
    if int(state.get("attempts", 0)) >= int(state.get("max_attempts", 3)):
        return "escalate"
    return "generate"
```

节点纪律：

- 返回 **partial dict**（只写自己产出的键）或 `None`；不要原地改 state。
- 预期内的失败写进 state（如 `status=failed` + 原因），不要用异常做业务分流。
- 真正的基础设施失败让它抛：session 会落 `failure.json` 供 recover。

## 4. 组装图

```python
# src/my_loop_app/graph.py
from functools import partial

from loop_graph_core.graph import END, GraphSpec
from loop_graph_core.gate import gate_node
from loop_graph_core.runtime import Runtime

from . import nodes


def build_graph(runtime: Runtime, llm) -> GraphSpec:
    return GraphSpec(
        entry="entry",
        nodes={
            "entry": partial(nodes.entry, runtime=runtime),
            "generate": partial(nodes.generate, runtime=runtime, llm=llm),
            "review": partial(nodes.review, runtime=runtime, llm=llm),
            "gate": partial(gate_node, runtime=runtime),
            "finalize": partial(nodes.finalize, runtime=runtime),
            "escalate": partial(nodes.finalize, runtime=runtime),
        },
        edges={"generate": "review", "gate": END, "finalize": END, "escalate": END},
        conditional_edges={"entry": nodes.route_entry, "review": nodes.route_after_review},
    )
```

`GraphSpec` 构造期就会拒绝「entry 不存在 / 边指未知节点 / 同节点双出边」。

## 5. 会话接线（CLI）

```python
# src/my_loop_app/cli.py
import argparse
from functools import partial
from pathlib import Path

from loop_graph_core.cli import Parser, emit_json, runtime_error, thread_id_arg
from loop_graph_core.clock import SystemClock, seeded_rng
from loop_graph_core.graph import recursion_limit
from loop_graph_core.interaction import ConsoleInteraction
from loop_graph_core.runtime import Runtime
from loop_graph_core.session import project, resume_thread, run_thread
from loop_graph_core.store import new_thread_id

from . import nodes
from .graph import build_graph
from .state import ALLOWED_KEYS, ENUMS, LIMITS, REDUCERS


def build_parser() -> argparse.ArgumentParser:
    parser = Parser(prog="my-loop-app")
    parser.add_argument("--home", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run")
    run.add_argument("--thread-id", type=thread_id_arg, default=None)
    run.add_argument("--seed", type=int, default=0)

    resume = sub.add_parser("resume")
    resume.add_argument("thread_id", type=thread_id_arg)
    group = resume.add_mutually_exclusive_group(required=True)
    group.add_argument("--approve", action="store_true")
    group.add_argument("--reject", metavar="理由")
    group.add_argument("--recover", action="store_true")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    clock = SystemClock()
    runtime = Runtime(home=args.home, clock=clock, interaction=ConsoleInteraction())
    spec = build_graph(runtime, llm=None)   # 换成你的 LLM
    options = dict(
        home=args.home, clock=clock, max_steps=recursion_limit(3, 3),
        limits=LIMITS, enums=ENUMS, allowed_keys=ALLOWED_KEYS, reducers=REDUCERS,
    )
    try:
        if args.command == "run":
            thread_id = args.thread_id or new_thread_id(clock, seeded_rng(args.seed))
            initial = {"thread_id": thread_id, "entry_mode": "run", "seed": args.seed,
                       "attempts": 0, "max_attempts": 3, "findings": []}
            final = run_thread(spec, initial, thread_id=thread_id, **options)
        else:
            decision = "approve" if args.approve else ("reject" if args.reject is not None else "recover")
            final = resume_thread(
                spec, args.thread_id, decision=decision, note=args.reject or "",
                recoverable_phases=nodes.RECOVERABLE_PHASES, **options,
            )
    except RuntimeError as exc:          # SessionError / RecursionLimitError / 业务错误
        return runtime_error(str(exc))
    emit_json(project(final, ("thread_id", "status", "phase")))
    return 0
```

## 6. 产物清单（提交点）

```python
from loop_graph_core.artifacts import collect_artifacts, write_manifest

manifest = collect_artifacts(directory)     # 扫描线程目录，排除 state/锁/快照/隐藏文件
write_manifest(directory, manifest)          # 原子写 artifacts.json = 最后一个提交动作
```

先写全部产物，再写清单：清单出现即代表产物齐全。导出用
`export_artifacts(directory, out_dir, names=[...])`。

## 7. 补丁落地（可选工具链）

```python
from loop_graph_core.store import repo_lock_dir, thread_lock
from loop_graph_core.toolkit import apply_patch, revert_patch

with thread_lock(directory):                          # 先线程锁
    with thread_lock(repo_lock_dir(home, repo)):      # 再仓库锁（顺序固定）
        preview = apply_patch(patch, repo, backup_root=directory / "backup",
                              declared_files=files, dry_run=True)
        result = apply_patch(patch, repo, backup_root=directory / "backup",
                             declared_files=files, dry_run=False, allow_write=True)
        # 出问题时：revert_patch(repo, backup_root=directory / "backup", dry_run=False, allow_write=True)
```

安全边界：只接受 modify/create；路径逃逸、符号链接、delete/rename/copy/mode/binary 一律拒绝；
写入前备份并校验，失败整体回滚。

## 8. LLM 接入

```python
from loop_graph_core.llm import build_llm, load_config, MockLLM

# 离线 / 测试：mock 按 (node_name, case_id) 查表
llm = MockLLM({"generate": {"default": {"draft": "..."}},
               "review": {"default": {"verdict": "pass"}}})

# 真实 provider：环境变量 > .env > 缺省（前缀缺省 LOOP_LLM，可参数化）
config = load_config(os.environ)                  # 无 key 默认 mock
llm = build_llm(config, mock_responses=MOCK)      # 非 mock 时自动接 transport
```

`complete_structured(llm, "review", request, validate)` 会在输出不合 schema 时带错误重问一次。

## 9. 测试清单（下游最低要求）

```python
from pathlib import Path
from loop_graph_core.testing import scan_nondeterminism


def test_deterministic_sources():
    # 时间与随机只能来自注入的 clock/rng；clock 实现自身豁免。
    assert scan_nondeterminism(Path("src"), exempt=[Path("src/my_loop_app/clock.py")]) == []
```

建议至少覆盖：

- [ ] `GraphSpec` 构造：非法引用被拒绝；
- [ ] 双引擎 parity：同一 spec 在 `minigraph` 与 `langgraph` 上终态一致
      （无 langgraph 时 `pytest.skip`）；
- [ ] run → `awaiting_approval` → approve → done；reject → 回主链；
- [ ] 失败 → `failure.json` 可恢复 → recover；不可恢复 → 拒绝；
- [ ] 线程冲突拒绝、锁超时；
- [ ] state 超限、未知键、非法枚举；
- [ ] 产物清单与导出；
- [ ] 确定性守卫。

## 10. 三锻接线

| 锻 | 下游怎么用 |
|---|---|
| A（coder 编码） | 编码后跑 `run`：失败自动落 `failure.json`，可 `resume --recover` 续跑；产物在线程目录 |
| B（Codex 对抗） | 只读：`inspect --history`、快照 `compare`、`artifacts.json`；不写线程 |
| C（main 验收） | `resume --approve/--reject` 人审；补丁 `apply` 预览→人审→`--write`；`rollback` 版本化 |

## 11. 常见坑

| 现象 | 原因 / 处理 |
|---|---|
| `StateValidationError: 未知 state 键` | `ALLOWED_KEYS` 漏了框架键（`phase`/`events`/`recover_phase`）或节点返回了 schema 外的键 |
| `StateValidationError: ['events'] 由引擎维护` | 节点返回了 `phase`/`events`；改由引擎记账 |
| `RecursionLimitError` | 图的环超过预算；调大 `max_steps`/`recursion_limit` 或检查死循环 |
| `LockTimeoutError` | 另一进程持锁；等待或调整 `LOOP_THREAD_LOCK_TIMEOUT` |
| `StateTooLargeError` | state 超过 256 KB；把大产物落盘，state 只存路径/摘要 |
| `RuntimeError: langgraph 未安装` | `pip install 'loop-graph-core[langgraph]'` 或 `LOOP_ENGINE=minigraph` |
| `recover 目标 phase 非法` | `recoverable_phases` 白名单不含该 phase，或 state 没有 `recover_phase` |
| 补丁 `cannot apply patch` | 非 git 树缺系统 `patch`；按错误提示安装 |
| 同一线程两个进程互相等待 | 锁序必须是线程锁 → 仓库锁；不要反向获取 |
| `pytest` 里 `work_value` 两次不同 | 节点用了模块级 `random`/`datetime.now`；改用注入的 `seeded_rng`/`clock` |
