# 02 图：规格、state 语义、双引擎 parity、门禁与恢复

> 目标：把「一次迭代」的定义写死：图是什么、state 怎么合并、两个引擎如何等价、
> 门禁/恢复如何跨进程、失败如何留下现场、并发如何串行化。

## 1. 图规格（单一真源）

```python
GraphSpec(
    entry: str,                                  # 入口节点，必须是 nodes 之一
    nodes: Mapping[str, NodeFn],                 # NodeFn(state) -> partial | None
    edges: Mapping[str, str] = {},                # 源 -> 目标 | END
    conditional_edges: Mapping[str, RouterFn] = {},  # 源 -> RouterFn(state) -> 目标 | END
)
```

构造期拒绝（`GraphSpecError`）：

- 节点名 / entry 使用保留哨兵 `END`；
- entry 不存在；静态边源/目标未知；条件边源未知；
- 同一节点同时出现在静态边与条件边（路由二义）。

执行语义：从 `entry` 开始，每步执行一个节点；条件边优先于静态边；两者都没有 → `END`。

## 2. state 语义（框架拥有，不外包给引擎）

一次 invoke 的 state 是普通 `Mapping[str, Any]`（推荐下游用 `TypedDict` 描述）。

| 规则 | 行为 | 实现 |
|---|---|---|
| 合并 | 缺省整键覆盖；有 reducer 的键 `reducer(旧, 新)` | `graph/state.py::merge_state` |
| reducer 来源 | 显式 `reducers=`，或 `extract_reducers(TypedDict)` 提取 `Annotated[T, fn]` | `graph/state.py` |
| 校验 | 每次节点 partial 合并前校验：未知键 / 枚举 / 列表上限 | `validate_state(limits, enums, allowed_keys)` |
| 初始 state | invoke 前校验一次 | 两引擎 `invoke` |
| 隔离 | 节点与路由函数拿到的是深拷贝；原地修改不生效 | 两引擎 |
| 记账 | 引擎维护 `phase`（当前节点名）与 `events`（追加 + 环形截断） | 两引擎 |
| 保留键 | 节点 partial 不得包含 `phase` / `events` | `ENGINE_OWNED_KEYS` |
| 失败 | 异常上附最后的合并 state（`exc.state`） | 两引擎 |

设计取舍：

- **不静默截断**：超上限直接失败，避免下游拿到「看似成功但已丢数据」的 state。
- **不静默丢弃未知键**：GDW 的引擎会拒绝未知键，LangGraph 原生会丢弃；适配器在包装器里补上拒绝。
- **events 的 reducer 不生效**：引擎拥有记账权；调用方若给 `events` 传 reducer，会被忽略（文档化）。

## 3. 引擎解析

```text
LOOP_ENGINE 未设置 ──► 装了 langgraph ? langgraph : minigraph
LOOP_ENGINE=minigraph ─► minigraph
LOOP_ENGINE=langgraph ─► 已装 ? langgraph : RuntimeError（安装提示）
LOOP_ENGINE=<其它> ────► ValueError（合法值列表）
```

`HAS_LANGGRAPH` 用 `importlib.util.find_spec` 探测；langgraph 只在真正编译时导入，
只用 minigraph 的下游不为重依赖付启动成本。

## 4. 双引擎 parity 契约

### 4.1 适配器结构

LangGraph 侧只有一个通道 `data: dict`：

```text
compiled.invoke({"data": state}, config={"recursion_limit": n})
         │
         ▼
  ┌─ LangGraph 调度（拓扑、条件边、步数上限）─┐
  │  wrapped_node(state):                    │
  │    current = state["data"]; current.phase = name
  │    track = current                       │  # 失败现场
  │    partial = node(deepcopy(current))      │
  │    校验 reserved / limits / enums / keys  │
  │    merged = merge(current, partial, reducers)
  │    merged.phase = name; events += [name]   │
  │    return {"data": merged}                │
  │  wrapped_router(state): 校验目标 → 映射 END │
  └──────────────────────────────────────────┘
```

这样 LangGraph 提供执行器与未来能力，框架保留 state 契约。

### 4.2 四面判据与读数

| 面 | 判据 | 读数 |
|---|---|---|
| transition trace | 节点调用序列相同 | 全部 parity 场景一致（`tests/test_engine_parity.py`，15 项） |
| 异常类型 | recursion 超限都映射为 `RecursionLimitError("recursion_limit")`，且 `exc.state` 相同 | 一致（含执行次数 n=5） |
| resume | 同一 state 重新 invoke（entry_mode 注入）终态一致 | 一致（`tests/test_session.py`） |
| 副作用 | 深拷贝隔离、逐步校验、未知键拒绝、reducer、phase/events | 全部一致（`tests/test_engine_parity.py`） |

### 4.3 已知差异（文档化，不掩盖）

- LangGraph 对节点异常的 **message** 会附加任务上下文
  （`During task with name ...`）；异常**类型**与 `exc.state` 保持一致。
- LangGraph 的 recursion 异常原生是 `GraphRecursionError`（`RecursionError` 子类），
  适配器映射后对外只见框架错误类型。

## 5. 门禁、恢复与失败

### 5.1 人审协议

```text
run     : entry(run)     → 主链 → gate: 写 gate.json(decision=none) + status=awaiting_approval → END
approve : entry(approve) → 回写 gate.json(approved) → finalize → END
reject  : entry(reject)  → 回写 gate.json(rejected, note) + revision_source=gate → 回主链
recover : entry(recover) → 目标 phase ∈ 白名单 → 回到该 phase
```

- `gate → END` 是静态边：审批永远发生在**下一个进程**，不依赖 checkpointer。
- `entry_node` 状态不符 / 非法 mode → `status=failed`，路由直接 END。
- `reject` 的业务计数（`gate_rejections`）由下游节点维护；框架只负责回写与注入。

### 5.2 recover 门禁（`session.resume_thread`）

1. `status == failed`；
2. `failure.json` 存在且 `recoverable == true`；
3. `recover_count < max_recover`（缺省 2：同一失败不许无限复活）；
4. 目标 phase（`state.phase` 或 `failure.phase`）∈ 下游白名单（空 = 不额外限制）；
5. 目标以 `state["recover_phase"]` 注入（引擎在 entry 前会把 phase 覆盖为 `entry`）。

不满足 → `ThreadStateError` / `RecoverRefusedError`（不 invoke、不计数）。

### 5.3 失败分类（缺省规则，可被下游覆盖）

| 异常 | error 码 | recoverable |
|---|---|---|
| `RecursionLimitError` | `recursion_limit` | false |
| `StateTooLargeError` | `state_too_large` | false |
| `StateValidationError` / `NodeOutputError` | `schema_invalid` | false |
| `LockTimeoutError` | `lock_timeout` | true |
| 其它 | `node_error` | true |

`failure.json` 字段：`{phase, error, recoverable, recover_count, traceback, dirty_artifacts[], timestamp}`；
traceback 先脱敏（Bearer / api_key / token / secret / password）再截断到 4000 字符。
**state 是恢复依据，failure.json 只是诊断**：二者不一致时以 state 为准。

### 5.4 两次 invoke 的写序

```text
成功 ：save_state(原子写) → save_snapshot(可恢复事务) → 返回
业务失败：save_state(failed) → save_snapshot → 上抛（CLI 可折算 exit 0）
运行失败：save_state(failed, exc.state) → failure.json → 上抛（exit 1）
```

## 6. 并发与锁

- 线程锁 `<thread_dir>/.lock`：先取**进程内 mutex**（OS 咨询锁不排除同进程线程），
  再轮询 OS 锁（POSIX `flock` / Windows `msvcrt.locking`）；超时抛 `LockTimeoutError`。
- 超时：`LOOP_THREAD_LOCK_TIMEOUT`（秒，缺省 10；非法值显式报错）。
- 锁文件被清理时按 **inode 复检**重试，不会分裂成两把独立的锁。
- 仓库级锁：`repo_lock_dir(home, repo)` 返回 `<home>/<app_dir>/locks/repo-<sha256[:16]>`；
  **锁序恒为线程锁 → 仓库锁**。
- `inspect` / `compare` 纯读不加锁；`rollback` 与 `run/resume` 同一线程锁。

## 7. 预算（recursion）

```text
L(N,G) = (N+1)(G+4) + N + 7
recursion_limit(N,G) = L(N,G) + 6
```

N=3、G=3 → L=38，limit=44；上限 N∈[1,10]、G∈[1,5] → 122。
公式来自 GDW 的最长路径推导；作为框架的预算工具保留，参数越界由下游校验。

## 8. 快照与回滚

- 每轮 invoke 后追加 `iterations/<n>/{state.json,diff.json}` + `history.json` + `current.json`；
- 快照只追加、不可变；回滚不删除快照；
- 元数据由下游注入（`save_snapshot(meta=...)`），框架只维护 `n / phase / timestamp`；
- 多文件提交有事务日志（`.pending.json`），中断后可补完，读者永远看到完整快照。
