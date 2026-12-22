# 15 原生能力 ADR：并行分支 Go，interrupt / checkpointer 维持 No-Go（#7 · 迭代 20）
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 口径票（B1）。基线：`07-langgraph-native.md`（0.2 评估：interrupt/并行 No-Go，checkpointer 依赖 interrupt）。
> 本 ADR 在「商业底座」需求下重评估，并落到 #38（并行契约）与 #37（实施）。

## 1. 决策摘要

| 能力 | 判定 | 理由 |
|---|---|---|
| **并行分支（fan-out / fan-in）** | **Go** | 商业产品的真实缺口：多路生成/验证、多源审查并行；单通道适配器（K2）是已知限制。本迭代实施。 |
| **checkpointer（LangGraph 原生）** | **No-Go（保持自研门禁协议）** | 现有 store（快照/diff/rollback）+ gate（跨进程暂停恢复）已覆盖；引入等于把 state 语义外包，违背 design-freeze D1。除非下游提出它独有的用例（如 time-travel 交互式调试）。 |
| **interrupt（LangGraph 原生）** | **No-Go（保持自研）** | 与现有门禁协议重复，且依赖 checkpointer。 |

结论：#37 的范围收敛为「并行分支实施」；interrupt / checkpointer 以本 ADR 记录 No-Go，需求变化时重开。

## 2. 并行分支契约（#38 的规格）

### 2.1 GraphSpec 扩展（向后兼容）

```python
@dataclass(frozen=True)
class GraphSpec:
    entry: str
    nodes: Mapping[str, NodeFn]
    edges: Mapping[str, str] = field(default_factory=dict)            # 旧：单静态边
    conditional_edges: Mapping[str, RouterFn] = field(default_factory=dict)
    parallel_edges: Mapping[str, tuple[str, ...]] = field(default_factory=dict)  # 新：fan-out
```

校验（构造期）：
- `parallel_edges` 的源必须在 nodes，目标必须是已知节点（**不允许 END**：分支必须自己收敛或终止）；
- 目标必须是**元组**（字符串 / 生成器会被逐元素静默拆图）且同一源下不得重复；空元组 = 无分支，等价于直接 END；
- 同一源不得同时出现在 `edges` / `conditional_edges` / `parallel_edges`；
- **并行可达的节点不得有条件边**（#46 M1）：并行超步里路由输入不完整，LangGraph 与 minigraph 的路由快照无法保证一致。范围 = fan-out 源本身，以及从任一 fan-out 目标可达的节点。替代：把路由放在 fan-out 之前，或让汇合节点直接写判定键、用静态边分流。

### 2.2 执行语义（BSP 超步模型，两引擎必须一致）

- 一次 invoke = 若干超步。每个超步：**当前 frontier 的全部节点各跑一次**（按节点名排序执行，保证确定性），收集它们的 partial 输出，统一经 reducer 合并进 state，合并后立刻 `validate_state`。
- 下一 frontier = 本超步所有节点的后继（静态边 / 条件路由 / fan-out 目标）之并集，**去重**；已在本超步执行过的节点不重复进入同一超步。
- 汇聚节点（fan-in）：在同一超步被多条分支指向时**只跑一次**；若不同分支在不同超步到达，节点可在后续超步再次被触发（与循环语义一致，由 `recursion_limit` 兜底）。
- **同键并发写的合并顺序**：同一超步内对同一键的多次写入，按**节点名升序**依次调用 reducer。非交换 reducer（如列表拼接之外的减法）在多写场景不安全，文档明确「并行写同键只保证按名序确定性」。
- 无 reducer 的键被并行多写 → `StateValidationError`（整键覆盖语义下这是歧义写，直接拒绝）。
- 递归预算：**每超步计 1 步**（与现有单节点步相比更宽，`recursion_limit` 公式不变，文档注明口径）。LangGraph 的 tick 在「恰好用完预算」时也判超限，适配器因此传 `recursion_limit = max_steps + 1`，并在包装器入口拦下多给的 1 步（02 §7）。
- `phase`/`events` 记账：`events` 记录每个超步实际执行的节点（按名序执行顺序），`phase` = 按名序最后执行的节点。

### 2.4 失败与恢复（#37 / #46）

- 失败现场：节点失败或超步合并失败时，`exc.state` = 超步开始前的 state，`phase` = 失败节点，`frontier` = 该超步的节点名单（引擎记账键，每次 invoke 开始时清掉）；半超步写入整批丢弃（原子性）。
- recover 重放（#46 M4）：若 `frontier` 恰是某个 fan-out 的全部目标，resume 把 `recover_phase` 指向该 fan-out 源，整超步重放（源节点会再次执行，需可重入）；否则回退到只补失败节点——兄弟分支的写入作废且不会重做，02 §5.2 明示该限制。

### 2.3 parity 判据

同一 GraphSpec、同一入口 state：minigraph 与 LangGraph 的终态、events（逐项）、错误行为一致。测试覆盖：菱形 fan-out/fan-in、分支长度不等、并行写同键（reducer）、并行无 reducer 写同键（报错）、fan-out 目标含未知节点（构造期报错）；#46 追加：递归边界（恰好用完预算仍成功）、预算耗尽时的失败现场、并行失败现场落定（歧义写先于 recursion）、并行超步失败后的 recover 重放。

## 3. 实施拆分

| 票 | 内容 |
|---|---|
| #38（B2） | `GraphSpec.parallel_edges` + 校验 + minigraph BSP 引擎 + LangGraph 适配器映射 + parity 测试 |
| #37（B3） | 在 #38 契约上补齐失败/恢复/记账细节，全量回归，更新 `02-graph.md` 与 `07-langgraph-native.md` |
| #46（收口） | 并行 parity 收口：路由快照限制（构造期拒绝）、递归边界换算、失败落定原子性、recover 整超步重放 |
