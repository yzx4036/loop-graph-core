# 模块地图

> 本文按 `src/loop_graph_core/` 的实际模块给出职责、关键入口、最小示例与相关测试/ADR。接口契约以代码与 [design/03-interfaces.md](design/03-interfaces.md) 为准。

## 总览

| 模块 | 职责 | 关键入口 |
|---|---|---|
| `graph` | 图规格、编译/执行、双引擎、state 校验、per-task DAG | `GraphSpec` / `compile_graph` / `build_graph` |
| `store` | 线程目录、原子写、锁、快照/历史/回滚、租户路径 | `thread_dir` / `thread_lock` / `save_state` / `tenant_app_dir` |
| `session` | run/resume/inspect 会话编排、失败收口、recover 约束 | `run_thread` / `resume_thread` / `inspect_thread` |
| `gate` | 门控节点、entry/gate 持久化、approve/reject/recover 分流 | `entry_node` / `gate_node` / `gate_payload` |
| `llm` | LLM 配置、provider 构建、结构化完成、流式与错误分层 | `load_config` / `build_llm` / `complete_structured` |
| `plugins` | 插件声明、通用 loader、声明式插件、哈希校验、allowlist、热插拔、CLI | `Plugin` / `plugin_node` / `PluginManager` / `PluginLoader` |
| `toolkit` | 外部命令、仓库安全读、补丁解析/应用/回滚 | `run_cmd` / `safe_repo_path` / `apply_patch` |
| `debug` | 传输无关的 DAP/CDP 客户端 | `DAPClient` / `CDPClient` |
| `context` | 安全文本检索、片段读取、文档分段索引 | `search_files` / `read_snippet` / `DocIndex` |
| `monitor` | 采样、快照 diff、阈值判定 | `SamplingSession` / `diff_snapshots` / `judge` |
| `config` | dataclass 配置加载/序列化/校验 | `FrameworkConfig` / `load_config` |
| `decision` | 单问决策原语（规则/LLM） | `Question` / `evaluate` / `HeuristicDecision` |
| `observability` | 可选日志/指标/trace（缺依赖时 no-op） | `span` / `safe_log` / `safe_count` |
| `artifacts` | 线程产物清单与导出 | `collect_artifacts` / `write_manifest` / `export_artifacts` |
| `clock` | 时钟抽象与可复现随机数 | `SystemClock` / `FixedClock` / `seeded_rng` |
| `runtime` | 节点运行时依赖注入容器 | `Runtime` |
| `errors` | 分层异常基类（配置/执行/协议/存储/外部服务） | `LoopGraphError` 及子类 |
| `cli` | CLI 共用工具（JSON 输出、错误码、thread_id 参数） | `Parser` / `emit_json` / `runtime_error` |

## graph

职责：定义 DAG/循环图规格并编译执行；提供 LangGraph 优先、minigraph 回退的双引擎；统一 state 合并/校验；支持 per-task DAG。

关键 API：

- 规格与编译：`GraphSpec`、`END`、`compile_graph`、`resolve_engine`、`CompiledGraph`。
- state：`merge_state`、`validate_state`、`extract_reducers`、`schema_keys`、`StateValidationError`。
- 预算：`longest_path`、`recursion_limit`。
- DAG：`DagSpec`、`NodeRegistry` / `NodeRegistrySnapshot`、`PredicateRegistry`、`build_graph`、`dag_to_state` / `dag_from_state`。

最小示例：

```python
from loop_graph_core.graph import END, GraphSpec, compile_graph, recursion_limit

spec = GraphSpec(
    entry="start",
    nodes={"start": lambda s: {"count": 0}, "bump": lambda s: {"count": s["count"] + 1}},
    edges={"start": "bump"},
    conditional_edges={"bump": lambda s: "bump" if s["count"] < 3 else END},
)
compiled = compile_graph(spec, max_steps=recursion_limit(3, 3))
final = compiled.invoke({"thread_id": "t1"})
```

相关测试/ADR：`tests/test_graph_core.py`、`tests/test_parity.py`、`tests/test_dag.py`；[design/02-graph.md](design/02-graph.md)、[design/09-dag-and-tool-loop.md](design/09-dag-and-tool-loop.md)、[design/15-native-parallel-adr.md](design/15-native-parallel-adr.md)。

## store

职责：线程目录与文件布局、原子 JSON 写入、线程锁、快照/历史/回滚、租户隔离路径、artifact 路径安全。

关键 API：

- 路径/ID：`thread_dir`、`tenant_app_dir`、`validate_thread_id` / `validate_tenant_id`、`safe_artifact_path`。
- 状态：`load_state` / `save_state`、`load_effective_state`、`load_failure` / `save_failure`。
- 锁：`thread_lock`、`repo_lock_dir`、`finish_pending`。
- 快照：`save_snapshot`、`load_history`、`current_snapshot`、`diff_snapshots`、`rollback`。

最小示例：

```python
from pathlib import Path
from loop_graph_core.store import thread_dir, thread_lock, save_state, load_state

d = thread_dir(Path("./tmp-home"), "demo-1")
with thread_lock(d):
    save_state(d, {"thread_id": "demo-1", "status": "running", "phase": "work"})
    state = load_state(d)
```

相关测试/ADR：`tests/test_thread_store.py`、`tests/test_tenant.py`；[design/18-multi-tenant-adr.md](design/18-multi-tenant-adr.md)、[design/19-persistence-side-effects-adr.md](design/19-persistence-side-effects-adr.md)。

## session

职责：把图执行包装成线程会话生命周期（run/resume/inspect），处理失败落盘、recover 约束与结果投影。

关键 API：`run_thread`、`resume_thread`、`inspect_thread`、`project`、`SessionError` / `RecoverRefusedError` / `ThreadStateError`。

最小示例：

```python
from pathlib import Path
from loop_graph_core.clock import SystemClock
from loop_graph_core.session import run_thread, inspect_thread

# spec 来自 graph 模块
final = run_thread(spec, {"thread_id": "t1"}, home=Path("./tmp"), thread_id="t1", clock=SystemClock(), max_steps=44)
summary = inspect_thread(Path("./tmp"), "t1", history=True)
```

相关测试/ADR：`tests/test_session.py`；[design/02-graph.md](design/02-graph.md)（门控/恢复语义）、[design/20-compatibility-contract.md](design/20-compatibility-contract.md)。

## gate

职责：通用门控节点。负责 entry_mode 分流、等待审批、落盘 gate/entry 文件，并提供 inspect 用的 payload。

关键 API：`entry_node`、`gate_node`、`gate_payload`、`GateRecord`、`PendingApprovalError`、`ENTRY_MODES`。

最小示例：

```python
from loop_graph_core.gate import gate_payload

payload = gate_payload({"status": "awaiting_approval", "phase": "review", "gate_reason": "human"})
```

相关测试/ADR：`tests/test_gate.py`；[design/02-graph.md](design/02-graph.md)、[design/03-interfaces.md](design/03-interfaces.md)。

## llm

职责：统一 LLM 配置与调用抽象；支持 mock / none（显式禁用）/ openai-compatible / anthropic provider；提供结构化输出完成与流式接口。

关键 API：

- 配置：`LLMConfig`、`load_config`、`build_llm`、`build_chat_llm`。
- 调用：`complete_structured`、`MockLLM`、`DisabledLLM` / `DisabledChatLLM`。
- 错误：`LLMError`、`LLMTransientError`、`LLMPermanentError`、`ProviderNotImplementedError`。

最小示例：

```python
import os
from loop_graph_core.llm import load_config, build_llm, complete_structured

llm = build_llm(load_config(os.environ))
result = complete_structured(llm, "review", {"draft": "..."}, validate=lambda x: x)
```

相关测试/ADR：`tests/test_llm.py`、`tests/test_llm_structured.py`；[design/08-provider-login.md](design/08-provider-login.md)、[design/13-subscription-direct.md](design/13-subscription-direct.md)、[design/17-managed-gateway-adr.md](design/17-managed-gateway-adr.md)。

## plugins

职责：受信插件的声明、通用 loader 抽象、声明式插件、校验、allowlist 管理、热插拔与安全边界（不执行未授权代码、不替换活跃图）。

关键 API：`Plugin`、`plugin_node`、`PluginManager`、`PluginLoader` / `default_loaders` / `LoadedPlugin`、`PluginInfo` / `PluginStatus`、异常类型（`PluginError` 等）。

声明式插件格式见 [docs/plugins.md](plugins.md) §3.1（`plugin.yaml` / `plugin.json` + 可选模板文件，节点 kind：`template` / `prompt` / `map` / `if`）。

最小示例：

```python
from pathlib import Path
from loop_graph_core.plugins import PluginManager

manager = PluginManager(Path("./tmp-home"))
status = manager.enable("demo-echo", Path("./echo-plugin"))
snapshot = manager.compose_registry()
```

相关测试/ADR：`tests/test_plugins.py`；[design/21-plugin-system-adr.md](design/21-plugin-system-adr.md)、[docs/plugins.md](plugins.md)。

## toolkit

职责：给节点提供安全的外部能力：命令执行、仓库内安全读、补丁解析与应用/回滚。

关键 API：

- 进程：`run_cmd`。
- 仓库：`safe_repo_path`、`read_text`、`grep_repo`、`extract_keywords`。
- 补丁：`parse_patch`、`check_rel_path`、`apply_patch`、`revert_patch`、`PatchApplyError`。

最小示例：

```python
from loop_graph_core.toolkit import run_cmd, apply_patch

proc = run_cmd(["python", "-V"], timeout=30)
# apply_patch(patch_text, repo, backup_root=..., declared_files=[...], dry_run=True)
```

相关测试/ADR：`tests/test_toolkit.py`、`tests/test_toolkit_apply.py`；[design/04-architecture.md](design/04-architecture.md)。

## debug

职责：传输无关的调试协议客户端（DAP/CDP），适配器负责真实传输。

关键 API：`DAPClient` / `DAPError`、`CDPClient` / `CDPTransport` / `CDPError`、`encode_message` / `read_message`。

最小示例：

```python
from loop_graph_core.debug import DAPClient

# client = DAPClient(adapter)
# client.initialize()
```

相关测试/ADR：`tests/test_debug.py`；[design/10-debug-protocol.md](design/10-debug-protocol.md)。

## context

职责：在受限根目录内做安全检索与片段读取，为 LLM/人工审查提供上下文输入。

关键 API：`search_files`、`read_snippet`、`DocIndex`、`PathEscapeError`。

最小示例：

```python
from loop_graph_core.context import search_files, read_snippet

matches = search_files(["docs/design"], "fake", include=["*.md"])
snippet = read_snippet("docs/design/12-full-demo.md", line=40, root=".")
```

相关测试/ADR：`tests/test_context.py`；[design/11-retrieval-and-monitoring.md](design/11-retrieval-and-monitoring.md)。

## monitor

职责：按固定间隔采样指标，落盘快照，做 diff 与阈值判定。

关键 API：`SamplingConfig`、`SamplingSession`、`Snapshot`、`diff_snapshots`、`ThresholdRule`、`judge`。

最小示例：

```python
from loop_graph_core.monitor import SamplingConfig, SamplingSession, ThresholdRule, judge

# session = SamplingSession(config=SamplingConfig(...), sampler=...)
# snapshots = session.run()
# verdict = judge(snapshots, {"memory": ThresholdRule(kind="max_growth", value=5)})
```

相关测试/ADR：`tests/test_monitor.py`；[design/11-retrieval-and-monitoring.md](design/11-retrieval-and-monitoring.md)。

## config

职责：框架配置 dataclass 的加载、校验与序列化；支持 env/JSON 文件覆盖。

关键 API：`FrameworkConfig`、`RuntimeConfig`、`LLMProviderConfig`、`ConfigError`、`load_config`（模块内）。

最小示例：

```python
from loop_graph_core.config import FrameworkConfig

cfg = FrameworkConfig()
payload = cfg.to_dict()
```

相关测试/ADR：`tests/test_config.py`；[design/14-framework-config.md](design/14-framework-config.md)。

## decision

职责：把“单个问题”做成可复用决策原语，支持启发式与 LLM 判定。

关键 API：`Question`、`Decision`、`DecisionModel`、`HeuristicDecision`、`LLMDecision`、`evaluate`。

最小示例：

```python
from loop_graph_core.decision import Question, evaluate, HeuristicDecision

q = Question(key="route", kind="choice", options=("fix", "ship"))
decision = evaluate([q], {"route_hint": "fix"}, model=HeuristicDecision())
```

相关测试/ADR：`tests/test_decision.py`；[design/16-decision.md](design/16-decision.md)。

## observability

职责：可选观测能力；缺少 opentelemetry/opencensus 时全部 no-op，不影响执行。

关键 API：`span`、`safe_log`、`safe_count`、`safe_observe`、`record_exception`。

最小示例：

```python
from loop_graph_core.observability import span, safe_count

with span("demo.step", engine="minigraph"):
    safe_count("demo.calls", 1)
```

相关测试/ADR：`tests/test_observability.py`；[design/04-architecture.md](design/04-architecture.md)。

## artifacts

职责：收集线程目录中的产物文件，写 manifest，并导出到目标目录。

关键 API：`collect_artifacts`、`write_manifest`、`export_artifacts`、`resolve_artifact`。

最小示例：

```python
from loop_graph_core.artifacts import collect_artifacts, write_manifest

write_manifest(thread_dir, collect_artifacts(thread_dir))
```

相关测试/ADR：`tests/test_artifacts.py`；[design/03-interfaces.md](design/03-interfaces.md)。

## clock

职责：把时间与随机性从业务逻辑中抽离，便于测试复现。

关键 API：`Clock`（协议）、`SystemClock`、`FixedClock`、`seeded_rng`。

最小示例：

```python
from loop_graph_core.clock import FixedClock
from datetime import datetime, timezone

clock = FixedClock(datetime(2026, 1, 1, tzinfo=timezone.utc))
now = clock.now()
```

相关测试/ADR：`tests/test_clock.py`。

## runtime

职责：节点执行时的依赖注入容器（clock/fs/cmd/llm/store 等），避免节点直接访问全局环境。

关键 API：`Runtime`（dataclass，字段见源码）。

最小示例：

```python
from loop_graph_core.runtime import Runtime
from loop_graph_core.clock import SystemClock

runtime = Runtime(clock=SystemClock())
```

相关测试/ADR：`tests/test_runtime.py`；[design/04-architecture.md](design/04-architecture.md)。

## errors

职责：统一异常分层，便于上层按“配置/执行/协议/存储/外部服务”分类处理。

关键 API：`LoopGraphError`、`ConfigFailure`、`ExecutionFailure`、`ProtocolFailure`、`StorageFailure`、`ExternalServiceFailure`。

相关测试/ADR：`tests/test_core_robustness.py`（覆盖面之一）；[design/04-architecture.md](design/04-architecture.md)。

## cli

职责：CLI 通用基建：UTF-8 JSON 输出、stderr 错误、thread_id 参数校验、统一退出码（0/1）。

关键 API：`Parser`、`emit_json`、`runtime_error`、`thread_id_arg`。

最小示例：

```python
from loop_graph_core.cli import Parser, emit_json

parser = Parser(prog="demo")
# args = parser.parse_args()
emit_json({"ok": True})
```

相关测试/ADR：`tests/test_cli.py`、`tests/test_interfaces_doc.py`；[design/03-interfaces.md](design/03-interfaces.md)。
