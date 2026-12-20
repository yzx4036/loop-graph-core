# 编码结果（0.1.0：LangGraph-first 反哺）

> 本文件记录 0.1.0 轮的交付；**0.x 最新读数以 [design-freeze](design/design-freeze.md) §4 为准**（0.3 迭代线见 [05-milestones](design/05-milestones.md)）。
> （115 passed、双引擎 parity、CI 全绿）。

> 仓库：`/Users/zxy/_Proj/_LangGraphProj/loop-graph-core` · 包名 `loop_graph_core` · 版本 0.1.0
> 环境：macOS（darwin），venv Python 3.14.6，pytest 9.2.0，ruff 0.17.8，langgraph 1.3.4
> 逐文件适配记录见 `docs/extraction-notes.md` §4；上游审计见 `docs/audit/upstream-audit.md`。

## 1. 本轮改动清单

| 模块 | 类型 | 内容 |
|---|---|---|
| `graph/engine.py` | 新增 | `LOOP_ENGINE` 解析、`compile_graph` 统一编译 |
| `graph/langgraph_engine.py` | 新增 | LangGraph 适配器（单通道 + 语义包装器 + 异常映射） |
| `graph/compiled.py` | 新增 | 统一 `CompiledGraph.invoke` |
| `graph/state.py` | 扩展 | `allowed_keys`、reducer、`extract_reducers`、`schema_keys`、`typed_dict` |
| `graph/minigraph_engine.py` | 扩展 | reducer/未知键参数；初始校验纳入失败现场 |
| `store.py` | 加固 | 进程内互斥、inode 复检、空闲清理、仓库级锁、快照 meta、体积上限可配 |
| `session.py` | 新增 | run/resume/recover、失败快照、快照、私有键落盘、inspect、result 投影 |
| `artifacts.py` | 新增 | 产物扫描/清单/导出/路径解析 |
| `llm.py` | 扩展 | 真实 transport（OpenAI 兼容 / Anthropic）、错误分类与重试、`.env`、前缀参数化 |
| `toolkit/*` | 新增 | 进程执行、仓库守卫、补丁解析、安全落地/回滚 |
| `testing.py` | 新增 | 确定性 AST 守卫、`FakeInteraction` |
| `cli.py` | 扩展 | `Parser`（用法错误退出 1）、`emit_json(out=...)` |
| `examples/minimal_demo` | 重写 | 走 session、双引擎切换、reducer、recover 成功路径、engine 命令 |
| `tests/*` | 新增/扩展 | 96 项测试 |
| `docs/*` | 重组 | 三锻文档全套 + 使用手册 + 审计；旧文档归档 |

## 2. 验收读数（真实跑过）

| # | 命令 | 读数 |
|---|---|---|
| 1 | `pip install -e ".[dev]"` + `pip install langgraph` | 成功（langgraph 1.3.4） |
| 2 | `.venv/bin/pytest -q` | `96 passed` |
| 3 | `.venv/bin/ruff check .` | `All checks passed!` |
| 4 | `python -m minimal_demo --home /tmp/lgc-readings engine` | `{"engine": "langgraph"}` |
| 5 | `run --engine minigraph --thread-id demo-minigraph --seed 42` | `rc=0`；`awaiting_approval`；`work#1=0.639427` |
| 6 | `run --engine langgraph --thread-id demo-langgraph --seed 42` | `rc=0`；与 #5 同终态、同 events |
| 7 | `run --thread-id demo-1 --seed 42 --fail; echo rc=$?` | `rc=1`；state=failed（phase=work）；`failure.json` recoverable=true |
| 8 | `resume demo-1 --recover` | `rc=0`；`awaiting_approval`；`work_runs=1` |
| 9 | `resume demo-1 --reject "证据不足"` | `rc=0`；`gate_rejections=1`；`work_runs=2` |
| 10 | `resume demo-1 --approve` | `rc=0`；`status=done`；history 3 轮（gate/gate/finalize） |

## 3. 语义决定

1. **引擎策略**：LangGraph 只作执行器，state 语义（深拷贝、逐步校验、phase/events、
   失败现场、reducer）由框架包装器实现；minigraph 是 parity 基准。
2. **未知键拒绝**：LangGraph 原生会丢弃未知键，适配器在 partial 校验时拒绝。
3. **异常映射**：`GraphRecursionError` → `RecursionLimitError("recursion_limit")`，并附 `exc.state`。
4. **失败现场**：以 state 为准；`failure.json` 仅诊断。
5. **落盘视图**：`_` 私有键不持久化；非 JSON 值显式报错。
6. **锁序**：线程锁 → 仓库锁；进程内 mutex 先于 OS 锁。
7. **确定性**：补丁备份 ID 用 pid + 进程内序号，不用 `uuid4`（由 AST 守卫约束）。

## 4. 已知限制

1. LangGraph 节点异常 message 会附加任务上下文（类型与失败现场一致）。
2. 适配器使用单通道 state，未利用 LangGraph 的多通道/并行 reducer。
3. 非 git 树的补丁落地依赖系统 `patch`。
4. 下游迁移（GDW / BFL）尚未开始，见 `design/05-milestones.md` M2。
