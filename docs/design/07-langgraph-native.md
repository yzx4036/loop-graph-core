# 07 LangGraph 原生能力评估（T9）
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 目标：在「单通道 data + 语义包装器」的适配结构下，判断 LangGraph 的
> checkpointer / interrupt / 并行分支 / 流式能否进入本框架，以及进入的代价。
> 证据：本机 `langgraph 1.3.4` 实跑（Python 3.14.6），读数见各节。
> 结论（0.2）：interrupt 与并行 0.2 不进入；checkpointer 只作为 interrupt 的前置，不单独引入。
> 0.4 复核：**并行分支 Go（已实施，见 `15-native-parallel-adr.md`）；interrupt / checkpointer
> 维持 No-Go**（同 ADR §1；本文 §2/§3 的评估仍是依据）。

## 1. 评估口径

判据三条，全满足才 Go：

1. **语义不破**：不改变 `02-graph` 的 state 契约（深拷贝、逐步校验、phase/events、失败现场）；
2. **双引擎可分**：minigraph 没有该能力时，降级路径必须明确（不能用就报错，不能静默变语义）；
3. **有真实收益**：解决下游真实痛点，而不是「LangGraph 有所以要有」。

## 2. checkpointer

**机制**：`builder.compile(checkpointer=...)` 后，每个 super-step 把通道值写入检查点；
`invoke(config={"configurable": {"thread_id": ...}})` 可续跑，`get_state_history` 可时间旅行。

**实测**（单通道 `data`）：

```python
app = g.compile(checkpointer=MemorySaver())
r1 = app.invoke({"data": {"n": 0}}, config={"configurable": {"thread_id": "t1"}})
r2 = app.invoke(Command(resume="approved"), config={"configurable": {"thread_id": "t1"}})
```

```text
interrupt result: {'data': {'n': 1}, '__interrupt__': [Interrupt(value={'reason': 'approval'}, ...)]}
resume result: {'data': {'n': 1, 'decision': 'approved'}}
checkpoints: 4 | latest values: {'data': {'n': 1, 'decision': 'approved'}}
```

**读数**：与单通道结构**兼容**；检查点数量 = 每次 super-step 一条。

**代价**：本框架已有文件式线程存储（state + iterations 快照 + rollback），checkpointer
会形成第二套检查点真源（内存/SQLite vs 线程目录），两者的一致性没有定义。

**结论：0.2 不单独引入**。它只在 interrupt 需要时作为前置一起评估。
**0.4 复核：维持 No-Go**（现有 store 快照/回滚 + 自研门禁已覆盖；理由见 ADR 15 §1）。

## 3. interrupt

**机制**：节点内 `interrupt(payload)` 暂停；图返回 `__interrupt__`；调用方用
`Command(resume=value)` 在同一 `thread_id` 上续跑。**必须**有 checkpointer。

**实测**：见 §2 - interrupt 在 `data` 通道下工作正常，续跑后节点从 `interrupt` 处继续，
返回 `decision=approved`。

**与本框架的冲突**：

1. 公开 API `CompiledGraph.invoke(state, config)` 只接受 state 映射；`Command` 是另一种入参形态；
2. 本框架的门禁协议是「gate 落盘 → END → 新进程 resume」，**故意不用 interrupt**
   （`02-graph` §5），引入 interrupt 等于提供第二套人审机制；
3. 失败快照/恢复语义需要重新定义（interrupt 不是失败，但也不是完成）。

**结论：0.2 No-Go**。若 0.3 要做，需要：`invoke(..., resume=...)` 入口、checkpointer 选项、
门禁协议二选一的明确文档，以及双引擎降级策略（minigraph 无 interrupt）。
**0.4 复核：维持 No-Go**（与自研门禁协议重复且依赖 checkpointer，见 ADR 15 §1）。

## 4. 并行分支（fan-out）

> 0.4 状态：**已实施**（#38 契约 / #37 失败·恢复·记账细节）。契约见
> `15-native-parallel-adr.md` §2，实现见 `graph/spec.py`（`parallel_edges`）、
> `graph/minigraph_engine.py`（BSP 超步 + 共享合并真源 `apply_superstep`）、
> `graph/langgraph_engine.py`（多出边 + 批次 reducer）。以下保留 0.2 的评估记录。

**机制**：同一源节点连两条边 → 两个节点在同一 super-step 并发执行。

**实测**：

```python
g.add_edge("start", "left"); g.add_edge("start", "right")
# left 写 {"a": 1}, right 写 {"a": 2}
```

```text
langgraph.errors.InvalidUpdateError: At key 'a': Can receive only one value per step.
Use an Annotated key to handle multiple values.
```

**读数**：并发写**同一普通键**直接失败；必须给该键配 reducer（或各分支写不相交的键）。
这与本框架的 reducer 机制方向一致，但暴露了一个新问题：**并发下的合并顺序不确定**，
reducer 必须满足交换律/结合律才能保证确定性（`operator.add` 满足；`dict.update` 不满足）。

**与本框架的冲突**（0.2）：`GraphSpec.edges` 是 `源 -> 单个目标`，条件边也只返回一个目标，
**规格层根本无法表达 fan-out**。要支持必须改规格模型（多目标边），并为每个并发键定义
确定性 reducer 契约。

**0.4 的解法**（ADR 15 §2）：规格新增 `parallel_edges`（同源多目标）；合并顺序不依赖
LangGraph 的写入顺序，而由框架在 `data` 通道 reducer 里按**超步批次 + 节点名升序**应用
reducer；无 reducer 的同键并行写直接 `StateValidationError`。失败快照取超步开始前的
state（`exc.state`，phase=失败节点），半超步写入整批丢弃。

**结论：0.4 已实施（Go）**。决策与 parity 判据见 ADR 15。

## 5. 流式

**机制**：`stream()` / `astream()` 产出逐 super-step 或逐 token 的块；与 checkpointer/并行无关。

**结论**：与本适配器结构无冲突，但它是 **LLM transport 层**的能力（`llm.py` 的流式请求/解析），
与图引擎解耦。归入 O3（transport 流式），不占 LangGraph 原生能力的决策位。

## 6. 汇总

| 能力 | 技术可行性 | 0.2 结论 | 0.4 结论（ADR 15） | 前置条件 |
|---|---|---|---|---|
| checkpointer | 兼容 | 不单独引入 | **No-Go（维持）** | 与 interrupt 一起评估 |
| interrupt | 兼容（需 checkpointer） | **No-Go** | **No-Go（维持）** | API 入口、门禁协议二选一、降级策略 |
| 并行分支 | 兼容（规格 0.4 起支持） | **No-Go（0.3+）** | **Go（已实施 #38/#37）** | `parallel_edges` + 批次 reducer（已完成） |
| 流式 | 无关图引擎 | 归 O3 | 归 O3 | transport 实现 |

## 7. 复现

```bash
# 装 langgraph 后，把 §2/§4 的片段存成 /tmp/spike_native.py 运行
.venv/bin/python /tmp/spike_native.py
```

读数绑定 `langgraph 1.3.4`；升级后须按本文件口径重跑。
