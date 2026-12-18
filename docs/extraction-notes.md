# 提取适配记录（extract）

> 任务：从 `game-design-workbench`（GDW）与 `bugfix-loop`（BFL）提取 `loop_graph_core`。
> 原则：能原样搬就原样搬；每处适配只属于以下四类之一：改包名/import、删业务常量、
> 把业务参数改成入参、提取交互适配器。
>
> 本文分两轮：
> - **第一轮（0.0.1）**：GDW 为主的机制提取（§1–§3）；
> - **第二轮（0.1.0）**：双仓全面审计后的 LangGraph-first 反哺（§4）。
> 全量审计矩阵见 [audit/upstream-audit.md](audit/upstream-audit.md)。

## 1. 逐文件适配清单

### `src/loop_graph_core/clock.py` ← GDW `clock.py`

- 原样复制，零适配（docstring 里的 `tests/test_determinism.py` 引用属于原注释，未改）。

### `src/loop_graph_core/store.py` ← GDW `store.py`

- 改 import：`from game_design_workbench.clock import Clock` → `from .clock import Clock`。
- 业务参数改入参（锻 C 验收补的机械适配）：原 `THREADS_SUBDIR = ".game-design-workbench/threads"`
  把下游名硬编码进框架，现改为
  - `DEFAULT_APP_DIR = ".loop-graph-core"`（框架默认应用目录名）与 `THREADS_DIRNAME = "threads"`；
  - `threads_root(home, app_dir=DEFAULT_APP_DIR)` 与 `thread_dir(home, thread_id, app_dir=DEFAULT_APP_DIR)`
    接受 `app_dir`；下游可传自己的目录名（如 GDW 未来迁移时传 `.game-design-workbench`）；
  - 符号链接逐段检查、逃逸双保险等逻辑原样保留，docstring 同步更新。
- 其余（state 原子写、线程锁、工件事务、快照/回滚）逐字保留。
- 业务参数改入参（锻 C 验收补的机械适配）：`new_thread_id` 不再写死下游前缀 `design-`，
  改为 `DEFAULT_THREAD_PREFIX = "loop"` + `new_thread_id(clock, rng, *, prefix=DEFAULT_THREAD_PREFIX)`；
  原 `THREAD_ID_RE`（绑定 `design-`）被删除，改为 `generated_thread_id_re(prefix)`，
  prefix 须匹配 `^[a-z][a-z0-9]*$`（非法抛 `ThreadIdError`）。
- 已知后续项：`GDW_LLM_*` 环境变量前缀仍在 `llm.py` 中沿用（本轮不改）。

### `src/loop_graph_core/llm.py` ← GDW `llm.py`

- 删业务常量：`DEFAULT_MOCK_RESPONSES`（decompose / generate / lenses / review 四组业务夹具）及
  其全部引用。
- 业务参数改入参：`MockLLM(responses)` 的 responses 改为必填，由调用方注入；
  `build_llm(..., mock_responses=...)` 的 mock 分支改为 `MockLLM(mock_responses or {})`。
- 保留的通用件：`LLM` 协议、`LLMConfig`、`LLMConfigError`、`ProviderNotImplementedError`、
  `NodeOutputError`、`complete_structured`、`load_config`、`MockLLM`、`UnimplementedLLM`、
  `build_llm`（后两者是 `ProviderNotImplementedError` 的自然宿主，属通用占位，非业务）。
- 未动：环境变量名 `GDW_LLM_*`（已知后续项，本轮不改）。

### `src/loop_graph_core/graph/spec.py` ← GDW `graph/spec.py`

- 只保留：`END`、`GraphSpecError`、`GraphSpec`、`longest_path`、`recursion_limit`。
- 未保留（业务）：`NodeDeps`、`Interaction` 协议（迁到 `interaction.py`）、
  `MAX_ITERATIONS_RANGE` / `MAX_GENERATION_ATTEMPTS_RANGE` / 缺省预算常量、
  `validate_budget_params`、全部 `route_*`、`build_planner_graph`、对 `graph.nodes` 的 import。
- 适配：`NodeFn` / `RouterFn` 从 `PlannerState` 改为 `Mapping[str, Any]`。

### `src/loop_graph_core/graph/state.py` ← GDW `graph/state.py`

- 未保留（业务）：`PlannerState`、`LIST_LIMITS`、`WEAKEST3_LEN`、`MECHANICS_SUMMARY_MAX`、
  `DIFFICULTY_CURVE_MAX`、`EVENTS_TAIL`、`LENS_FINDING_KEYS`、`LENS_SEVERITIES`、
  `LENS_SUMMARY_MAX`、`ENUMS`、`STATE_KEYS`，以及 `validate_state` 里 weakest3 /
  mechanics_summary / sim_stats / 未知键的专项校验。
- 业务参数改入参：`validate_state(state, *, limits=None, enums=None)`，默认空（不校验业务键）；
  只做「列表上限」与「枚举取值」两类通用校验。
- `merge_state` 返回 `dict[str, Any]`（不再返回 `PlannerState`）。

### `src/loop_graph_core/graph/minigraph_engine.py` ← GDW `graph/minigraph_engine.py`

- 改 import：`game_design_workbench.graph.spec/state` → `.spec` / `.state`；
  `PlannerState` → `dict[str, Any]`，`EVENTS_TAIL` 不再从业务 state 导入。
- 业务参数改入参：`run_graph(..., limits=None, enums=None)`，对初始 state 与每个节点 partial
  都透传给 `validate_state`。
- 删业务特判：初始校验不再豁免 `entry_mode`（GDW 的 entry 节点契约专属）。
- `events` 环形上限改为 `limits["events"]`，缺省 `EVENTS_TAIL = 50`（模块常量）。

### `src/loop_graph_core/interaction.py` ← GDW `cli.py`

- 提取交互适配器：`_ConsoleInteraction` → `ConsoleInteraction`，
  `_NonInteractiveInteraction` → `NonInteractiveInteraction`；
  `Interaction` 协议从 GDW `graph/spec.py` 一并迁入。

### `src/loop_graph_core/gate.py` ← GDW `graph/nodes/{entry.py,gate.py,common.py}`

- 保留：`ENTRY_FILE`、`ENTRY_MODES`、`GATE_FILE`、`DEFAULT_GATE_REASON`、`gate_payload`、
  `write_json`、`entry_node`、`gate_node`（含私有 `_write_gate` / `_bump_recover_count`）。
- 业务参数改入参：`entry_node(..., recoverable_phases=())`；GDW 的 `RECOVERABLE_PHASES`
  白名单不进入框架（由下游传入）。
- 依赖替换：`NodeDeps` → 本包 `Runtime`（`home` / `clock` / `interaction`）；
  `PlannerState` → `Mapping[str, Any]`。
- 未保留（业务）：`ArtifactPathError`、`TierNotImplementedError`、`resolve_thread_artifact`、
  `record_escalation`、`write_text`、`DEFAULT_MAX_GENERATION_ATTEMPTS`、`MAX_ERROR_DETAIL`。

### `src/loop_graph_core/cli.py` ← GDW `cli.py`

- 提取 kit 三件：`emit_json`、`runtime_error`、`thread_id_arg`。
- 适配：`_thread_id_arg` 私有名改为公开 `thread_id_arg`（kit 对外可用）；
  `EXIT_RUNTIME_ERROR = 1` 在本模块本地定义（GDW 的常量定义在其 cli 模块内）。

### `src/loop_graph_core/runtime.py` ← 新文件

- `@dataclass(frozen=True) Runtime(home: Path, clock: Clock, interaction: Interaction)`。

## 2. BFL 参考项（本轮不实现）

| 参考点 | BFL 位置 | 处理 |
|---|---|---|
| minigraph 的 `Annotated[T, reducer]` 归并语义 | `src/*/minigraph.py` | 记录为后续迭代参考，不复制代码 |
| llm transport（真实 provider 调用） | `src/*/llm.py` | 记录为后续迭代参考，不复制代码 |

BFL 只读参考，未修改、未复制业务代码。

## 3. 来源仓只读确认

- GDW：只做 `cp`（clock.py / store.py）与读取，未写入任何文件。
- BFL：只读取文件，未写入。

## 4. 第二轮反哺（0.1.0，LangGraph-first）

> 原则同上：机制提取、业务参数改入参、去领域常量。所有反哺代码均写入本仓，
> 上游仓只读（未修改、未复制业务代码）。

### 4.1 bugfix-loop → loop-graph-core

| 目标 | 来源 | 适配 |
|---|---|---|
| `graph/engine.py` | `runtime.py`（71 行） | `BUGFIX_ENGINE` → `LOOP_ENGINE`；`resolve_engine` 保留「自动/强制/显式错误」语义；新增 `compile_graph` 统一入口 |
| `graph/langgraph_engine.py` | `runtime.py` + `graph.py` + `docs/spike-langgraph.md`（GDW） | 不照搬 StateGraph 装配；改为「单通道 `data` + 包装器」：深拷贝、逐步校验、phase/events、异常映射与失败现场，解决 GDW spike 的四面差异 |
| `graph/state.py`（reducer） | `state.py`（62 行）+ `minigraph.py::_extract_reducers` | `Annotated[T, reducer]` 提取为 `extract_reducers`；`merge_state(reducers=...)`；`schema_keys` 辅助未知键校验 |
| `graph/minigraph_engine.py` | `minigraph.py`（132 行） | 保留本框架的 `GraphSpec` 单一真源，不引入第二个图 API；补 reducer/未知键参数 |
| `llm.py`（transport） | `llm.py`（428 行） | `BUGFIX_LLM_*` → 前缀参数（缺省 `LOOP_LLM`）；错误分类/退避/`Retry-After`/`.env` 原样保留；`StructuredChatAdapter` 接回本框架的结构化协议 |
| `store.py`（锁加固） | `runner.py::file_lock/_acquire_lock/_remove_unused_thread_dir` | 错误类型统一为 `LockTimeoutError`；保留进程内 mutex、inode 复检、空闲目录清理 |
| `store.py::repo_lock_dir` | `runner.py::repo_lock_path` | 返回锁目录（配合 `thread_lock`），锁序线程 → 仓库 |
| `session.py` | `runner.py`（run/resume/失败快照/冲突拒绝）+ GDW `cli.py`（失败记录/recover） | 业务 state 键、业务错误类型、phase 白名单改为下游注入 |
| `toolkit/process.py` | `tools.py::run_cmd` | 原样（补 `check=False` 显式化） |
| `toolkit/repo.py` | `tools.py`（safe_repo_path/read_text/grep_repo/extract_keywords/repo_sandbox） | 去掉 `.bugfix-loop` 硬编码，改 `ignore=` 入参 |
| `toolkit/patch.py` | `tools.py`（解析段） | 原样；`patch_unavailable_reason` 一并迁入 |
| `toolkit/apply.py` | `runner.py`（apply/revert 段） | 去掉线程 state 依赖：`apply_patch/revert_patch` 接收 `backup_root`；`uuid4` 改为 pid+进程内序号（确定性守卫） |
| `tests/test_engine_parity.py`（模式） | BFL 同名测试（329 行） | 判据加强：不再只要求「是否超限」一致，异常类型与 `exc.state` 也必须一致 |

### 4.2 game-design-workbench → loop-graph-core

| 目标 | 来源 | 适配 |
|---|---|---|
| `session.py`（失败记录/recover/result） | `cli.py` 的 `_failure_record/_classify_failure/_redact_traceback/_resume_locked/_result` | 业务异常类型、phase 白名单、result 字段表改入参；退出码折算留给下游 |
| `artifacts.py` | `graph/nodes/finalize.py::collect_artifacts` + `graph/nodes/common.py::resolve_thread_artifact` | 文件名/排除项改模块参数；`ArtifactPathError` 保留 |
| `artifacts.py::export_artifacts` | `export.py` | 只取「复制产物 + 路径守卫」的通用机制；GDD/数值表/原型包等业务导出不进入 |
| `testing.py` | `tests/test_determinism.py` + `tests/conftest.py` | AST 守卫原样；`FakeInteraction` 原样；扫描函数参数化目录与豁免 |
| `store.py::save_snapshot(meta=...)` | `store.py` 快照段 | 去掉 `review_attempts/verdict` 业务键，改下游注入 |
| `store.py::save_state(max_bytes=...)` | `store.py` 体积守卫 | 上限可配，缺省不变 |
| `cli.py::Parser` / `emit_json(out=)` | GDW/BFL 的 CLI 契约 | 用法错误统一退出码 1；`--out` 先写文件再打印 |

### 4.3 环境变量前缀收口（第一轮遗留项）

第一轮记录「`GDW_LLM_*` 仍在 llm.py 沿用」。第二轮已参数化：

- `load_config(env, prefix="LOOP_LLM")`、`chat_from_env(prefix=...)`、`env_names(prefix)`；
- 下游迁移时可传 `prefix="GDW_LLM"` / `"BUGFIX_LLM"`，行为不变；
- 线程锁超时改为 `LOOP_THREAD_LOCK_TIMEOUT`。

### 4.4 有意未搬

| 项 | 出处 | 理由 |
|---|---|---|
| `nodes.py` 业务节点 | BFL | 领域语义 |
| brief / lenses / sim / templates / prototypes | GDW | 领域语义 |
| verify「先红后绿」语义 | BFL `nodes.verify` | 依赖 `test_cmd` 与业务判定 |
| Hunk 级业务路由 | GDW `graph/spec.py` | 领域路由 |

### 4.5 第二轮来源仓只读确认

- BFL：只读取源码与测试，未写入。
- GDW：只读取源码、测试与设计文档，未写入。

