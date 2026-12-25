# 03 接口：Python API、CLI 契约与 JSON 形状
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 目标：下游只依赖本文件描述的接口。签名以 `src/loop_graph_core/**` 为准，
> 本文件与代码不一致时以代码为准并视为文档缺陷。
> 版本策略：0.1.0 阶段 API 可调整；破坏性变更必须进 `design-freeze` 与 CHANGELOG。

## 1. Python API（按模块）

### 1.1 `loop_graph_core.graph`

```python
from loop_graph_core.graph import (
    END, GraphSpec, GraphSpecError,                # 图规格
    compile_graph, resolve_engine, ENGINES, ENGINE_ENV, HAS_LANGGRAPH,
    CompiledGraph,                                 # .engine / .invoke(state, config=None)
    RecursionLimitError, run_graph,                # minigraph 直接入口
    StateValidationError, validate_state, merge_state,
    extract_reducers, schema_keys,                 # TypedDict 辅助
    longest_path, recursion_limit,                 # 预算
)

compiled = compile_graph(
    spec,
    max_steps=recursion_limit(3, 3),
    engine=None,             # None = 按 LOOP_ENGINE / 是否安装自动选择
    limits={"events": 50},
    enums={"status": ("running", "done")},
    allowed_keys={"status", "events", "phase"},
    reducers=extract_reducers(MyState),
)
final = compiled.invoke(initial_state, config={"recursion_limit": 44})
```

`GraphSpec(entry, nodes, edges={}, conditional_edges={}, parallel_edges={})`；节点签名
`NodeFn(state) -> Mapping | None`，路由签名 `RouterFn(state) -> str`，并行边
`parallel_edges: Mapping[str, tuple[str, ...]]`（目标不得是 `END`）。

### 1.2 `loop_graph_core.store`

```python
from loop_graph_core.store import (
    DEFAULT_APP_DIR, thread_dir, threads_root, repo_lock_dir, new_thread_id,
    thread_lock, save_state, load_state, safe_path, staged_artifacts, save_json_atomic,
    save_failure, load_failure, save_snapshot, load_history, current_snapshot,
    list_snapshots, compare_snapshots, restore_snapshot, load_effective_state,
    finish_pending, diff_states,
    StoreError, LockTimeoutError, ThreadConflictError, StateTooLargeError,
    ThreadIdError, UnsafePathError, ArtifactCommitError,
)

directory = thread_dir(home, "thread-1")                # 缺省 app_dir=".loop-graph-core"
with thread_lock(directory, timeout_s=None, cleanup_if_unused=False):
    save_state(directory, state, max_bytes=None)       # 原子写 + 体积守卫
    save_snapshot(directory, state, clock=clock, meta={"status": state["status"]})
```

**thread_id 规则**（`validate_thread_id`，全平台统一）：单段目录名，
`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`；另外拒绝 Windows 保留设备名
（`CON` / `PRN` / `AUX` / `NUL` / `COM1-9` / `LPT1-9`，含 `nul.txt` 这类带扩展名形式）
与结尾点 / 空格（Windows 上会变成设备或别名，例如 `abc.` 与 `abc` 是同一目录）。

**durability 等级**（C07 / M5）：

| 等级 | 保证 | 手段 |
|---|---|---|
| 进程崩溃安全 | 崩溃后 state 要么是旧值、要么是新值，绝不半截 | 文件 fsync + `os.replace` |
| 断电 / 掉盘持久 | rename 与新建目录项本身也落盘 | 目录 fsync（POSIX 且成功时；首次建线程目录连父目录一起）。失败或 Windows 不支持 = 降级，由 `store.fsync_dir` 观测信号暴露 |

两个等级分开声明：目录 fsync 失败不影响业务写入（只有持久性降级）。

**路径安全的承诺边界**（M4）：`trusted_root` 只拒绝「访问开始前已存在」的链接根，
写侧在提交点再复查一次；检查与 open/replace 之间的并发换链无法用纯路径 API 完全消除
（POSIX 可再收紧，Windows 无 stdlib 手段）。

### 1.3 `loop_graph_core.session`

```python
from loop_graph_core.session import (
    run_thread, resume_thread, inspect_thread, project,
    invoke_thread, persistable_state, failure_record, classify_failure,
    SessionError, ThreadNotFoundError, ThreadStateError, RecoverRefusedError,
    RESULT_FIELDS, MAX_RECOVER_COUNT,
)

final = run_thread(
    spec, initial_state,
    home=home, thread_id="t1", clock=clock, max_steps=44,
    engine=None, limits=None, enums=None, allowed_keys=None, reducers=None,
    auto_approve=False, auto_approve_cap=4,
    business_errors=(),                # 下游的业务失败类型：只落 state，不写 failure.json
    snapshot_meta=lambda state: {"status": state.get("status")},
)
final = resume_thread(spec, "t1", home=home, clock=clock,
                      decision="approve",      # approve | reject | recover
                      note="", max_steps=44,
                      recoverable_phases=("work", "gate"),  # 失败节点授权；空 = 不限制
                      replay_sources=None,                 # 重放源授权；None = 不限制
                      max_recover=2)
summary = inspect_thread(home, "t1", history=True)
```

恢复相关的 state 契约：`run_thread` / `resume_thread` 会向 state 注入
`entry_mode` / `gate_note` / `recover_phase`；运行期失败时还会原子写入恢复元数据
`state["failure"] = {id, phase, error, recoverable, recover_count}`（`failure.json` 只是
诊断副本）。调用方若用 `allowed_keys` 限制键集，必须允许这些键；引擎自有键
（`phase` / `events` / `frontier` / `frontier_source`）不参与该校验。

### 1.4 `loop_graph_core.gate` / `runtime` / `interaction` / `cli`

```python
from loop_graph_core.gate import entry_node, gate_node, gate_payload, write_json, ENTRY_MODES
from loop_graph_core.runtime import Runtime                # Runtime(home, clock, interaction, app_dir=".loop-graph-core")
from loop_graph_core.interaction import Interaction, ConsoleInteraction, NonInteractiveInteraction
from loop_graph_core.cli import Parser, emit_json, runtime_error, thread_id_arg, EXIT_RUNTIME_ERROR
```

### 1.5 `loop_graph_core.llm`

```python
from loop_graph_core.llm import (
    # 结构化协议（节点只依赖它）
    LLM, MockLLM, complete_structured, NodeOutputError,
    LLMConfig, LLMConfigError, load_config, build_llm, env_names,
    # 文本 transport
    ChatLLM, OpenAICompatLLM, AnthropicLLM, MockChatLLM, StructuredChatAdapter,
    chat_from_env, parse_json_object, load_env,
    LLMError, LLMTransientError, LLMPermanentError, LLMResponseError,
    StreamingChatLLM, iter_sse,
    post_json_with_retry, backoff_delay, classify_status,
)

# 流式（transport 层；非 SSE 响应整体产出一次）
for chunk in OpenAICompatLLM(base_url, api_key, model).stream(system, user):
    ...
```

配置口径（G11）：`chat_from_env(env=...)` 的全部配置都读该 env（不再混读
`os.environ`）；显式设置但非法的值（非数字、负数、非有限）抛 `LLMConfigError`，
不静默回落。单个 SSE 事件的 data 有上限（`MAX_SSE_EVENT_CHARS`），超长即中止。

### 1.6 `loop_graph_core.artifacts` / `testing` / `toolkit`

```python
from loop_graph_core.artifacts import (
    ARTIFACTS_FILE, collect_artifacts, write_manifest, export_artifacts,
    resolve_artifact, ArtifactPathError,
)
from loop_graph_core.testing import (
    FakeInteraction, find_nondeterminism_violations, scan_nondeterminism,
)
from loop_graph_core.toolkit import (
    run_cmd, safe_repo_path, read_text, grep_repo, extract_keywords, repo_sandbox,
    parse_patch, patch_real_path, patch_target_paths, check_rel_path,
    find_patch, patch_unavailable_reason,
    apply_patch, revert_patch, PatchResult, PatchApplyError, PatchEntry,
)
```

`run_cmd(cmd, cwd=None, timeout=300, input_text=None) -> (退出码, 输出)`
**永不抛未分类异常**：非法命令 / cwd（含 NUL、cwd 不是目录）→ `(127, 说明)`；
超时 → `(124, 说明)` 并终止进程树；输出是尾部（`MAX_OUTPUT` 上限，边读边截尾）。
底层是共享的受控执行器 `loop_graph_core._process`（有界输出、总截止时间、进程树清理）。

### 1.7 `loop_graph_core.decision`

稳定性：**实验**（design-freeze §3-C 未列入稳定清单，按实验层对待）。

```python
from loop_graph_core.decision import (
    Decision, DecisionError, DecisionModel, HeuristicDecision, LLMDecision, Question, evaluate,
)
from loop_graph_core.llm import MockChatLLM

questions = [
    Question(key="tone", kind="choice", options=("正式", "轻松")),
    Question(key="quality", kind="score", scale=(0.0, 10.0)),
    Question(key="ship", kind="noul"),
]
decision = evaluate("面向企业的技术白皮书", questions)          # 缺省 HeuristicDecision
chat = MockChatLLM(
    # mock 按 system 提示里的 [tag] 取回复：决策器的 tag 是 "decision"。
    {"decision": {"tone": {"正式": 0.6, "轻松": 0.4}, "quality": {"value": 8.0}, "ship": {"yes": 0.9, "no": 0.1}}}
)
decision = evaluate("面向企业的技术白皮书", questions, model=LLMDecision(chat))  # 或换成 LLM 判定
decision.results["tone"]        # 例如 {"正式": 0.6, "轻松": 0.4}
decision.confidence["tone"]    # 0..1
decision.best("tone")          # ("正式", 0.6)：概率最高的选项
```

`Question` 支持 `choice` / `noul` / `score` 三种题型。`Decision` 是 frozen dataclass，
真实字段只有 `results` 与 `confidence`（`frozen` 只冻结字段本身；内部的映射仍是普通
dict，不做深层不可变），另有 `best(key)` 取最高概率选项。解析 / 校验失败统一抛
`DecisionError`（它同时是 `ValueError` 与 `ConfigFailure`，旧的 `except ValueError`
写法继续有效）。

### 1.8 `loop_graph_core.observability`

稳定性：**实验**（钩子协议；缺省 no-op，钩子失败绝不影响业务）。

```python
from loop_graph_core.observability import (
    NoopObservability, Observability, Span, get_observability, set_observability,
    safe_count, safe_log, safe_observe, span,
)

previous = set_observability(NoopObservability())   # 换成你自己的 Observability 实现
try:
    with span("job.run", engine="minigraph") as handle:
        handle.set_attribute("batch", 3)
        safe_count("job.items", outcome="ok")
finally:
    set_observability(previous)            # 恢复旧实现（None = no-op）
```

埋点只放安全元数据（引擎名、步数、时长、provider 名等）；适配器的 `record_error`
只收到安全摘要（类型名 + 脱敏短摘要），原始异常不出框架。数据分类见 §4.1。

### 1.9 `loop_graph_core.errors`

稳定性：异常层级是**兼容承诺**（design-freeze §3-D）：类名与第一基类不变。

```python
from loop_graph_core.errors import (
    LoopGraphError, ConfigFailure, ExecutionFailure, ProtocolFailure,
    StorageFailure, ExternalServiceFailure,
)
from loop_graph_core.graph import END, GraphSpec, compile_graph

spec = GraphSpec(entry="a", nodes={"a": lambda s: {}}, edges={"a": END})
compiled = compile_graph(spec, max_steps=4)

try:
    compiled.invoke({})
except StorageFailure:      # 粗分诊：存储 / 锁 / 会话 / 工件
    raise
except LoopGraphError:      # 兜住全部框架异常
    raise
```

具体异常仍声明在各自模块（如 `graph.state.StateValidationError`、
`store.StoreError`），只是额外挂一个分类标记；旧的 `except ValueError` /
`except RuntimeError` 写法继续有效。

## 2. CLI 契约（下游 CLI 照此实现）

参考实现：`examples/full_demo`（独立发行 `loop-graph-full-demo`，覆盖框架全部能力；
安装方式见 [usage](../usage.md) §1 与 [12-full-demo](12-full-demo.md)）。

```text
<prog> [--home DIR] [--engine minigraph|langgraph] <command> [...]

run      [--thread-id ID] [--seed N] [--fail]
resume   THREAD_ID (--approve | --reject REASON | --recover)
inspect  THREAD_ID [--history]
engine
```

规则：

| 项 | 契约 |
|---|---|
| stdout | 成功时**恰好一个 JSON**（两空格缩进、中文不转义） |
| stderr | 人类可读的错误 / 提示；成功时可以为空 |
| 退出码 | 只有 `0`（执行到终态或门禁）与 `1`（运行/用法错误） |
| `--home` | 状态根目录，写在子命令之前 |
| 线程冲突 | 已存在非空线程目录 → 拒绝（换 thread_id 或 resume） |
| `awaiting_approval` | 不是失败：exit 0，用 `resume` 继续 |

## 3. JSON 形状

持久化落盘使用 v1 信封（对象类为 `{"schema_version": 1, "kind": "...", "payload": {...}}`，
`history.json` 为 `{"schema_version": 1, "kind": "history", "items": [...]}`）；
公共读取 API 解包后返回下列业务形状。

**v0 兼容与信封判别规则**：无 `schema_version` 的裸对象/裸列表按 v0 读取；带
`schema_version` 的对象仅当 `kind` 属于已知框架信封 kind（`state` / `failure` /
`snapshot_state` / `snapshot_diff` / `current` / `history`）或含 `payload` / `items`
时才判为信封。因此 `{"schema_version": 7, "kind": "report"}` 仍按 v0 业务 state 读取；
`{"schema_version": 1, "kind": "state"}`（缺 `payload`）按信封明确拒绝。
**保留键冲突**：仅当业务 state 同时含 `schema_version` 且（`kind` 属于已知框架信封
kind，或含 `payload` / `items`）时才按信封解释；旧 state `{"schema_version": 7,
"kind": "report"}` 仍按 v0 可读。若业务 state 使用已知框架 kind 或 `payload` / `items`
组合，须先迁移改名。
信封细节与兼容矩阵见 [19-persistence-side-effects-adr.md](19-persistence-side-effects-adr.md) §8
与迁移指南 M31。

### 3.1 `state.json`

任意 JSON 对象（下游 schema）。框架维护 `phase`（字符串）与 `events`（字符串列表）；
`_` 开头的键不会落盘。失败时另有会话元数据 `failure`
（`{id, phase, error, recoverable, recover_count}`）：恢复授权的最小真源，与失败 state
一起原子提交；并行失败现场还会有引擎键 `frontier` / `frontier_source`（下次 invoke 时清掉）。

`failure` 键的判定：缺失 = 旧检查点（回退读 `failure.json` 的旧格式记录）；存在但形状/类型
无效 = 拒绝恢复（fail closed），不回退。业务失败同样会绑定新的 `failure`（`recoverable=false`），
不继承旧的可恢复授权。

### 3.2 `failure.json`

```json
{
  "id": 1,
  "phase": "work",
  "error": "node_error",
  "recoverable": true,
  "recover_count": 0,
  "traceback": "Traceback (most recent call last): ... (脱敏, ≤4000 字符)",
  "dirty_artifacts": [],
  "timestamp": "2026-12-18T03:00:00+00:00"
}
```

纯诊断副本：`id` / `phase` / `error` / `recoverable` / `recover_count` 与
`state["failure"]` 对齐（gate 回写时以 state 元数据为准），便于把文件归属到具体一次失败。
恢复入口不依赖它（写失败不影响 recover）；只有 state 里没有 `failure` 键时才回退读它，
且只接受旧格式（无 `id`）。收尾快照失败会写 `error=snapshot_error` 的封条：此时任何
`resume` 都被拒绝（即使 state 标记没能落盘）。

### 3.3 `gate.json`

```json
{
  "reason": "prototype_package",
  "decision": "none | approved | rejected",
  "note": "",
  "evidence_gap": true,
  "timestamp": "2026-12-18T03:00:00+00:00"
}
```

### 3.4 快照索引（`iterations/history.json` 的单条）

```json
{ "status": "awaiting_approval", "n": 1, "phase": "gate", "timestamp": "..." }
```

`n / phase / timestamp` 由框架维护；`status` 等来自下游 `save_snapshot(meta=...)`。
`iterations/current.json` 是 `{"n": 1}`。

### 3.5 `artifacts.json`

`{ "相对路径": "相对路径", ... }`：线程目录内的真实普通文件（排除 state/.lock/failure/清单自身、
`iterations/`、`.tmp/`、隐藏文件与符号链接）。

### 3.6 result 投影

`project(state, fields)`：按字段表取值，缺失键显式 `null`。
缺省 `RESULT_FIELDS = ("status", "thread_id", "phase")`；下游传自己的字段表即可。

## 4. 环境变量

| 变量 | 缺省 | 作用 |
|---|---|---|
| `LOOP_ENGINE` | 自动 | 强制 `minigraph` / `langgraph` |
| `LOOP_THREAD_LOCK_TIMEOUT` | `10` | 线程锁超时（秒） |
| `LOOP_LLM_PROVIDER` | 有 key 时 openai-compatible，否则 mock | provider |
| `LOOP_LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI 兼容端点 |
| `LOOP_LLM_API_KEY` | — | 密钥（也可用 `OPENAI_API_KEY` / `ANTHROPIC_API_KEY`） |
| `LOOP_LLM_MODEL` | provider 缺省 | 模型名 |
| `LOOP_LLM_TIMEOUT` | `120` | 单次请求超时（秒）；显式设置但非法 → `LLMConfigError` |
| `LOOP_LLM_MAX_RETRIES` | `2` | 瞬时错误重试次数；显式设置但非法 → `LLMConfigError` |

LLM 变量前缀可参数化：`load_config(env, prefix="GDW_LLM")`。

### 4.1 数据分类与日志口径（S02）

三档，所有日志 / 观测字段 / 诊断文件都按它归类：

| 档 | 含义 | 例 |
|---|---|---|
| **允许记录** | 结构化、非敏感，可原样进日志 / 观测字段 / 告警 | engine、超时秒数、退出码、计数、错误码、HTTP 状态码、线程数 |
| **必须脱敏** | 可能含敏感内容，出日志或诊断文件前必须脱敏并限长 | 模型输出摘录、stderr 摘录、failure traceback、HTTP 响应摘要、命令输出 |
| **禁止记录** | 凭据及其派生形态，任何渠道都不写 | API key / token / 密码、Authorization 头、`.env` 原值、完整 prompt 或文件正文作为字段 |

各模块现状：

| 模块 | 现状 |
|---|---|
| `redact.redact_secrets` | 统一脱敏入口（前缀级 + 值级 + base64 形态），`llm` / `session` / `provider_login` / `observability` 共用 |
| `session.failure_record` | 只记异常摘要：类型 + 最内层位置 + 脱敏限长消息；不落完整 traceback（栈帧源码行与完整消息可能含 prompt / 文件正文） |
| `llm` transport | 错误摘要先脱敏再限长；`LLMConfig.api_key` 为 `repr=False`；`OpenAICompatLLM` / `AnthropicLLM` 的 key 只在私有槽位（`__slots__` + 只读 property，`__getstate__` 剥离，pickle 不带出） |
| `observability.span` | 适配器的 `record_error` 只收到安全视图（类型名 + 脱敏短摘要）；`manager.__exit__` 按标准上下文管理协议仍拿到原始异常，适配器**不得**原样持久化它（处理责任在下游） |
| `provider_login` | CLI 输出摘要脱敏；观测只记超时等元数据，不记命令与输出 |
| `subscription` | 错误摘要脱敏；状态码可记 |
| `store` / `session` 观测 | 只记 outcome / bytes / duration 等数值，不记路径内容或 state 值 |
| `toolkit.process.run_cmd` | **返回** `(退出码, stdout+stderr 的尾部)`：属于「必须脱敏」档的原始数据；框架不打印它，调用方写日志前必须脱敏。命令字符串会带调用方参数，禁止把密钥拼进命令 |

守卫测试示例（`tests/test_llm_transport.py::test_transport_api_key_is_not_exported`）：

```python
llm = OpenAICompatLLM(base_url="http://x", api_key="sk-SECRET", model="m")
assert "sk-SECRET" not in repr(llm)          # 禁止记录
with pytest.raises(TypeError):
    vars(llm)                               # __slots__：没有 __dict__
assert "sk-SECRET" not in repr(pickle.loads(pickle.dumps(llm)))
assert llm.api_key == "sk-SECRET"            # 只读取用
```

## 5. 兼容策略

- `0.x`：API 可调整；每个破坏性变更必须同时更新本文件、`design-freeze` 与 CHANGELOG（若有）。
- 语义变更（合并、校验、异常、退出码）必须有 parity 测试。
- 新增可选参数不得改变旧调用的行为。
