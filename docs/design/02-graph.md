# 02 图：规格、state 语义、双引擎 parity、门禁与恢复
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 目标：把「一次迭代」的定义写死：图是什么、state 怎么合并、两个引擎如何等价、
> 门禁/恢复如何跨进程、失败如何留下现场、并发如何串行化。

## 1. 图规格（单一真源）

```python
GraphSpec(
    entry: str,                                  # 入口节点，必须是 nodes 之一
    nodes: Mapping[str, NodeFn],                 # NodeFn(state) -> partial | None
    edges: Mapping[str, str] = {},                # 源 -> 目标 | END
    conditional_edges: Mapping[str, RouterFn] = {},  # 源 -> RouterFn(state) -> 目标 | END
    parallel_edges: Mapping[str, tuple[str, ...]] = {},  # 源 -> 并行分支目标（fan-out）
)
```

构造期拒绝（`GraphSpecError`）：

- 节点名 / entry 使用保留哨兵 `END`；
- entry 不存在；静态边源/目标未知；条件边源未知；并行边源未知；
- 并行边目标未知、指向 `END`（分支必须自己收敛或终止）或同一源下重复；
- 并行边目标不是元组（字符串 / 生成器会被逐元素静默拆图）；空元组 = 无分支，等价于直接 `END`；
- 同一节点同时出现在静态边 / 条件边 / 并行边中的任意两种（路由二义）；
- **并行可达的节点带条件边**：fan-out 源本身，或从任一 fan-out 目标可达的节点。
  并行超步里路由输入不完整，两引擎无法给出一致的路由快照（#46 M1）；
  替代方案是把路由放在 fan-out 之前，或让汇合节点直接写判定键、用静态边分流。

执行语义（BSP 超步模型，两引擎一致）：从 `entry` 起，每个超步把当前 frontier
的全部节点各跑一次（按节点名升序、读同一快照，彼此看不到对方的写入），收集
partial 后统一按名序经 reducer 合并，合并后校验；下一 frontier = 本超步所有节点
后继（静态边 / 条件路由 / fan-out 目标）的并集，去重后进入下一超步，空则结束。
汇聚节点在同一超步被多条分支指向时只跑一次；不同超步到达则再次触发（与循环
语义一致，由 recursion 预算兜底）。**每个超步计 1 步递归预算**（不是每个节点 1 步）。
同一超步内对同一键的多次写入按节点名升序应用 reducer；无 reducer 的键被并行
多写是歧义写，直接报错（`StateValidationError`）。

失败时 `exc.state` 是超步开始前的现场（`phase` = 失败节点），并记录该超步的
`frontier`（引擎记账键，每次 invoke 开始时清掉）；半超步的写入整批丢弃。
入口校验与超步后校验同口径：引擎自有键（`phase` / `events` / `frontier` /
`frontier_source`）不参与 `allowed_keys` / `limits` / `enums`（G01）。

## 2. state 语义（框架拥有，不外包给引擎）

一次 invoke 的 state 是普通 `Mapping[str, Any]`（推荐下游用 `TypedDict` 描述）。

| 规则 | 行为 | 实现 |
|---|---|---|
| 合并 | 缺省整键覆盖；有 reducer 的键 `reducer(旧, 新)` | `graph/state.py::merge_state` |
| reducer 来源 | 显式 `reducers=`，或 `extract_reducers(TypedDict)` 提取 `Annotated[T, fn]` | `graph/state.py` |
| 校验 | 每次节点 partial 合并前校验：未知键 / 枚举 / 列表上限；每个超步合并后再校验整份 state | `validate_state(limits, enums, allowed_keys)` |
| 初始 state | invoke 前校验一次 | 两引擎 `invoke` |
| 隔离 | 节点与路由函数拿到的是深拷贝；原地修改不生效 | 两引擎 |
| 记账 | 引擎维护 `phase`（按名序最后执行的节点名）与 `events`（按执行顺序追加 + 环形截断） | 两引擎 |
| 保留键 | 节点 partial 不得包含 `phase` / `events` / `frontier` / `frontier_source` | `ENGINE_OWNED_KEYS` |
| 失败 | 异常上附最后的合并 state（`exc.state`）；并行超步失败时附失败超步的 `frontier` 与产生它的 `frontier_source` | 两引擎 |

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

LangGraph 侧只有一个通道 `data`，它的值是**超步写入批次** `_BspBatch{base, step, writes}`
（`base` = 批次前 state，`writes` = 节点名 → partial）：

```text
compiled.invoke({"data": state}, config={"recursion_limit": n})
         │
         ▼
  ┌─ LangGraph 调度（拓扑、并行多出边、条件边、步数上限）─┐
  │  wrapped_node(channel):                              │
  │    batch = channel["data"]; current = flush(batch)    │  # 待落定批次先物化
  │    current.phase = name                               │
  │    partial = node(deepcopy(current))                   │
  │    校验 reserved / limits / enums / keys               │
  │    return {"data": (batch.step + 1, name, partial)}    │
  │  data reducer(prev, write):                            │
  │    同一批次号 → 收进 writes（与线程完成顺序无关）        │
  │    新批次号   → 先落定上一批：apply_superstep(...)       │
  │  wrapped_router(channel): flush → 校验目标 → 映射 END    │
  └───────────────────────────────────────────────────────┘
```

`flush` 就是 `apply_superstep`（`graph/minigraph_engine.py`）：按节点名升序合并、
同键无 reducer 多写拒绝、追加 `events`、`phase`=最后执行的节点、合并后校验。这样
LangGraph 提供执行器（并行分支是原生 superstep 并行），框架保留 state 契约，两个
引擎的合并逻辑是同一份代码；批次号来自通道值自身，不依赖 LangGraph 内部步数元数据。

### 4.2 四面判据与读数

| 面 | 判据 | 读数 |
|---|---|---|
| transition trace | 节点调用序列相同（并行场景只比较多重集合：分支在线程池里完成顺序不定） | 全部 parity 场景一致（`tests/test_engine_parity.py`，含并行 6 项） |
| 异常类型 | recursion 超限都映射为 `RecursionLimitError("recursion_limit")`，且 `exc.state` 相同 | 一致（含执行次数 n=5） |
| resume | 同一 state 重新 invoke（entry_mode 注入）终态一致 | 一致（`tests/test_session.py`，含并行图 recover） |
| 副作用 | 深拷贝隔离、逐步校验、未知键拒绝、reducer、phase/events、并行半超步原子性 | 全部一致（`tests/test_engine_parity.py`） |

### 4.3 已知差异（文档化，不掩盖）

- LangGraph 的 recursion 异常原生是 `GraphRecursionError`（`RecursionError` 子类），
  适配器映射后对外只见框架错误类型。
- 并行分支在 LangGraph 里真的是并发执行：**节点调用顺序**由线程调度决定；多分支同时
  失败时哪个异常胜出也受调度影响。state、events 与合并顺序仍然确定（合并按节点名
  升序在 reducer 里完成，见 §4.1；`phase` = 按名序最后执行的节点）。
- 异常 message 逐字参与 parity 比较：在锁定的 langgraph 版本上两引擎一致
  （`tests/test_engine_parity.py` 即判据）；升级后若出现任务上下文等附加内容，先红再归一化。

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
2. 失败可恢复：`state["failure"].recoverable`（授权元数据随失败 state 原子提交）；
   **只有 `failure` 键真正缺失**（旧检查点）才回退 `failure.json`，且只接受旧格式记录（无 `id`）。
   键存在但形状/类型无效 → 直接拒绝（`RecoverRefusedError`），不当成「没有元数据」；
3. `recover_count < max_recover`（缺省 2：同一失败不许无限复活；计数同样以 state 元数据为准）；
4. **失败节点授权**：目标 phase（`state.phase` 或失败记录里的 phase）∈
   `recoverable_phases` 白名单（空 = 不额外限制）；
5. **重放源授权**：若重放目标被替换为 fan-out 源（见下），它必须 ∈ `replay_sources`
   （`None` = 不限制）；两项授权都在 session 入口一次性校验；
6. 目标以 `state["recover_phase"]` 注入（引擎在 entry 执行前会把 phase 覆盖为 `entry`）。

并行超步失败时还记录两个引擎记账键（每次 invoke 开始时清掉）：

- `state["frontier"]`：失败超步的节点名单；
- `state["frontier_source"]`：产生该 frontier 的上一超步已执行节点（真实执行位置）。

recover 的重放规则：

- 优先在 `frontier_source` 里找目标集合恰好等于 `frontier` 的 fan-out 源；唯一命中则 `recover_phase` 指向它，**整个失败超步被重放**（源节点会再次执行，必须可重入）。多个 fan-out 源目标集合相同也不受影响（只认真实执行过的那些）。
- 旧检查点没有 `frontier_source`：退回全图反查，唯一命中才允许自动恢复，歧义抛 `RecoverRefusedError`（宁可拒绝，也不重放一个从未执行的超步）。
- 找不到可重放的源则退回只补失败节点：兄弟分支的写入已整批作废且**不会重做**，下游的 join 必须能接受不完整输入（明确的限制，不是隐含行为）。
- 白名单 `recoverable_phases` 始终按失败 phase 判定。

不满足 → `ThreadStateError` / `RecoverRefusedError`（不 invoke、不计数）。

entry gate（`gate.entry_node`）同口径：`recoverable_phases` 缺省 `None` = 不限制（G06）；
给定时对「重放目标」与失败元数据里的失败 phase 任一命中即放行，不会因会话已授权的
重放目标二次拒绝（C04）。它同步的诊断记录核心字段（`id` / `phase` / `error` /
`recoverable` / `recover_count`）必须与 `state["failure"]` 一致，不得把旧记录伪装成当前失败。

### 5.3 失败分类（缺省规则，可被下游覆盖）

| 异常 | error 码 | recoverable |
|---|---|---|
| `RecursionLimitError` | `recursion_limit` | false |
| `StateTooLargeError` | `state_too_large` | false |
| `StateValidationError` / `NodeOutputError` | `schema_invalid` | false |
| `LockTimeoutError` | `lock_timeout` | true |
| 其它 | `node_error` | true |

业务失败（`business_errors`）不写 `failure.json`，但会把 `state["failure"]` 绑定到本次失败
并置 `recoverable=false`（不继承旧的可恢复授权）。
收尾快照失败用 `snapshot_error`（不可恢复）。

`failure.json` 字段：`{id, phase, error, recoverable, recover_count, traceback, dirty_artifacts[], timestamp}`；
traceback 先脱敏（Bearer / api_key / token / secret / password）再截断到 4000 字符。
**state 是恢复依据，failure.json 只是诊断**：恢复授权元数据（`state["failure"]`：
`{id, phase, error, recoverable, recover_count}`）与失败 state 一起原子提交；诊断副本
写失败不影响 recover，旧记录也不会被误认作本次失败（按 state 元数据判定）。

### 5.4 两次 invoke 的写序

```text
成功 ：save_state(原子写) → save_snapshot(可恢复事务) → 返回
        └─ 快照失败：save_state(failed, snapshot_error 不可恢复) → 上抛（封死重复执行）
           └─ 标记也写不进 state：failure.json 封条 → resume 对任何 decision 都拒绝
业务失败：save_state(failed + failure 元数据, 不可恢复) → save_snapshot（失败不覆盖原始业务异常）→ 上抛（CLI 可折算 exit 0）
运行失败：save_state(failed + failure 元数据) → failure.json（尽力）→ 上抛（exit 1）
```

## 6. 并发与锁

- 线程锁 `<thread_dir>/.lock`：先取**进程内 mutex**（OS 咨询锁不排除同进程线程），
  再轮询 OS 锁（POSIX `flock` / Windows `msvcrt.locking`）；超时抛 `LockTimeoutError`。
- 两个阶段共用一个 monotonic deadline：总等待 ≈ `timeout`，而不是每阶段各等一份（C02）。
- 进程内 mutex 注册表按引用计数管理，归零即移除：常驻服务跑大量不同线程不会累积（C06）。
- 超时：`LOOP_THREAD_LOCK_TIMEOUT`（秒，缺省 10；非法值显式报错）。
- 锁文件被清理时按 **inode 复检**重试，不会分裂成两把独立的锁。
- 仓库级锁：`repo_lock_dir(home, repo)` 返回 `<home>/<app_dir>/locks/repo-<sha256[:16]>`；
  **锁序恒为线程锁 → 仓库锁**。
- `inspect` / `compare` 纯读不加锁；`rollback` 与 `run/resume` 同一线程锁。
- 原子替换（state / failure / 快照发布）：**只在 Windows** 对读句柄占用做有界重试
  （读者窗口是毫秒级），窗口耗尽仍失败则包装为 `StoreError`（原异常在 `__cause__`）；
  POSIX 的 rename 不受读句柄影响，权限错误第一次即抛（G03 / M1）。
- 路径安全的**承诺边界**（M4）：`trusted_root` 拒绝「访问开始前已存在」的链接根，
  写侧在提交点再复查一次；检查与 open/replace 之间的并发换链无法用纯路径 API 完全消除
  （POSIX 目录句柄相对操作可再收紧，Windows 无 stdlib 手段）。

## 7. 预算（recursion）

```text
L(N,G) = (N+1)(G+4) + N + 7
recursion_limit(N,G) = L(N,G) + 6
```

N=3、G=3 → L=38，limit=44；上限 N∈[1,10]、G∈[1,5] → 122。
公式来自 GDW 的最长路径推导；作为框架的预算工具保留，参数越界由下游校验。

### 7.1 超步口径与 LangGraph 换算

两个引擎都按**超步**计 1 步：恰好用完预算且 frontier 为空 = 成功；第 `max_steps + 1`
个超步要开始时抛 `RecursionLimitError("recursion_limit")`。

LangGraph 的 tick 先查步数上限再查任务：图恰好在第 `max_steps` 个超步收敛时也会抛
`GraphRecursionError`。适配器因此给 LangGraph 传 `recursion_limit = max_steps + 1`，
并在包装器入口拦下「多给的 1 步」（第 `max_steps + 1` 个超步的节点不执行，直接抛
`RecursionLimitError`，`exc.state` = 用完预算时的 state）。这样两引擎的 trace、
失败现场与最终判定完全一致；代价是 LangGraph 侧会为这一步做任务准备（路由函数会
像 minigraph 计算后继那样执行一次），但节点本身不跑。

## 8. 快照与回滚

- 每轮 invoke 后追加 `iterations/<n>/{state.json,diff.json}` + `history.json` + `current.json`；
- 快照只追加、不可变；回滚不删除快照；
- 元数据由下游注入（`save_snapshot(meta=...)`），框架只维护 `n / phase / timestamp`；
- 多文件提交有事务日志（`.pending.json`），中断后可补完，读者永远看到完整快照；
- durability 分两级（C07 / M5）：文件 fsync + `os.replace` 保证**进程崩溃安全**；
  **断电/掉盘持久** 只有在目录 fsync 成功且父目录已持久化时才成立（POSIX 上已做，首次
  创建线程目录时连父目录一起 fsync）。失败或平台不支持时写入仍成功，但持久性降级：
  该事实通过 `store.fsync_dir` 观测信号（`ok` / `error` / `unsupported`）暴露，
  不谎报为断电安全。
