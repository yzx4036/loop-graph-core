# 19 持久化格式演进 + 外部副作用语义 ADR（#54 / 迭代 31）

> 状态：已接受（最小基线）。适用版本：0.7.0.dev0。
> 关联：#43/#69（服务化/网关）、#44（租户隔离）、`store.py` / `session.py` / `graph/*`。

## 1. 背景

审计 backlog（M01/M02）指出两类缺口：
- **M01**：持久化数据无显式 schema 版本、无旧版本 fixture/升级降级矩阵、不可恢复数据处理策略不成文。
- **M02**：节点可能产生外部副作用；框架对“至少一次/至多一次”、幂等键、节点执行后崩溃/提交中断/重复恢复缺少成文语义与故障演练。

本 ADR 给出**当前基线语义 + 演进规则 + 演练读数**；不在本迭代引入破坏性格式迁移。

## 2. 当前持久化面（事实）

> 下表是 ADR 立项时的 v0 基线；v0.7.0.dev0（#71 / 迭代 34）落地后的 v1 信封见 §8。

| 对象 | 路径 | 形状（当前） | 写入方式 |
|---|---|---|---|
| 线程 state | `<thread>/state.json` | JSON 对象（业务 state；框架不强制业务键） | `save_state`：临时文件 + `os.replace` 原子提交；体积守卫 `MAX_STATE_BYTES` |
| 失败现场 | `<thread>/failure.json` | `{error, node, state, ...}` 诊断对象 | 原子写；仅诊断，不作为恢复真源 |
| 迭代快照 | `<thread>/iterations/<n>/{state,diff}.json` | state=对象；diff=对象 | 只追加、不可变 |
| 快照索引 | `<thread>/iterations/{history.json,current.json}` | history=`[{iteration,...}]`；current=`{iteration,...}` | 原子写 |
| 线程锁 | `<thread>/.lock` | 锁文件 | flock/msvcrt + 进程内 mutex |

**现状缺口**：除 DAG `schema_version` 外，state/history/current/snapshot/failure 均无 `schema_version` 字段；读取时按“对象/字段存在”宽松解释。

## 3. 决策：格式演进策略

1. **真源**：`state.json` 是恢复真源；`failure.json`/events 仅诊断。任何演进不得让诊断文件影响恢复正确性。
2. **版本化原则（前向兼容优先）**：
   - 新写入允许新增字段（additive）；读取方必须忽略未知字段（已有 `allowed_keys` 仅用于 state 业务校验，不用于持久化信封）。
   - 破坏性变更（删字段/改语义/改类型）必须引入显式 `schema_version` 并提供迁移函数；无迁移不得读取。
   - 未标版本的旧文件视为 `schema_version=0`（隐式 v0）。
3. **信封（迭代 34 已落地，见 §8）**：
   ```json
   {"schema_version": 1, "kind": "<kind>", "payload": { /* 现有对象 */ }}
   ```
   或对现有顶层对象新增可选 `"schema_version": 1`（additive）。选择前者（迁移边界
   清晰方案）作为 v1；读取兼容 v0 裸对象 / 裸列表。
4. **不可恢复数据**：校验失败/JSON 损坏/未知高版本 -> 抛 `StoreError`/`StateValidationError` 明确失败；**不静默清空、不自动覆盖**。运维侧保留原文件供人工处理。
5. **命名空间**：格式版本独立于包版本；包版本可前进而格式版本不变。

## 4. 兼容矩阵（基线）

> 口径：#54 立项时本矩阵是对未来的要求；实际 reader / envelope 在 #71 / 迭代 34 落地（见 §8）。

| 写入版本 | 读取版本 | 结果 | 策略 |
|---:|---:|---|---|
| v0（无版本，当前） | 当前代码 | 可读 | 保持：按对象读取 |
| v0 | 未来代码（支持 v0） | 可读 | 必须保留 v0 reader |
| v1（未来 additive） | 当前代码（v0） | 仅当字段 additive 且 v0 reader 忽略未知字段时可读 | 要求 additive |
| vN+1（未来破坏性） | 当前代码 | 拒绝（显式错误） | 需升级代码 |
| 损坏/半写 | 当前代码 | 拒绝（JSON/校验错误） | 不自动修复；原子写保证不出现半写提交（崩溃窗口见 §5） |
| 旧 failure.json 缺字段 | 当前代码 | 仅诊断路径容忍；不影响 state 恢复 | failure 非真源 |

## 5. 外部副作用语义

框架定位：**编排/状态容器**，不直接执行外部业务副作用；副作用发生在用户节点/工具调用中。

| 语义 | 现状 | 要求 |
|---|---|---|
| 执行语义 | **至少一次（at-least-once）可能**：节点执行成功但进程在 state 提交前崩溃时，恢复后可能重放节点 | 节点/工具必须设计为幂等，或由业务提供幂等键 |
| 提交原子性 | state 写入为原子替换；产物提交通过暂存+replace；但“节点副作用”与“state 提交”不在同一事务 | 文档化：副作用不回滚 |
| 重复恢复 | `resume/recover` 基于已持久化 state；若 state 未包含节点完成标记，节点可再次执行 | 业务节点应写入完成标记/去重键 |
| 故障窗口 | (A) 副作用已发生、state 未写入 -> 重放；(B) state 写入中崩溃 -> 原子写保证旧或新完整文件；(C) 提交后崩溃 -> 已持久化 | A 需幂等；B/C 由 store 保证 |
| 并发 | 线程锁/租户隔离避免同线程并发写；跨租户隔离路径 | 网关/服务化层需额外请求幂等键（见 ADR 17） |

## 6. 故障演练（可复跑）

脚本：`scripts/drill_side_effects.py`（stdlib，无副作用外部依赖）。

演练项与读数（脚本输出 JSON）：
- `atomic_state_write_crash_window`：模拟写 state 前崩溃 -> 旧 state 保持完整。
- `node_side_effect_before_commit`：副作用计数器+1 但提交前抛错 -> state 未前进，副作用已发生（证明至少一次风险）。
- `idempotent_node_replay`：用幂等键去重 -> 重放不重复副作用。
- `corrupt_state_rejected`：损坏 JSON 被拒绝，不静默清空。
- `unknown_future_version_rejected`（模拟）：高版本信封被拒绝（策略演练）。

运行：
```bash
python scripts/drill_side_effects.py
python scripts/drill_side_effects.py --record docs/design/19-side-effects-drill.json
```

## 7. 验收映射

- ADR：本文。
- 兼容矩阵：§4。
- 故障演练脚本与读数：§6 + `scripts/drill_side_effects.py` + 记录文件。
- 实施（已完成，见 §8）：state 信封 schema_version、v0->v1 reader、兼容矩阵测试
  `tests/test_persistence_schema.py`。

## 8. 实施状态（v0.7.0.dev0，#71 / 迭代 34）

`store.SCHEMA_VERSION = 1`。以下持久化对象写入 v1 信封；读取兼容 v0（无
`schema_version` 字段的裸对象 / 裸列表），读到 v0 不回写、不就地迁移，下一次正常
`save_*` 才写 v1。公共 API 签名与返回的业务形状不变。

| 对象 | 路径 | v1 信封（落盘） | kind | 读取入口 |
|---|---|---|---|---|
| state | `<thread>/state.json` | `{schema_version, kind, payload}` | `state` | `load_state`（返回业务 dict） |
| failure | `<thread>/failure.json` | `{schema_version, kind, payload}` | `failure` | `load_failure`（返回业务 dict / 缺失 None） |
| 快照 state | `iterations/<n>/state.json` | `{schema_version, kind, payload}` | `snapshot_state` | `load_snapshot`（返回业务 dict） |
| 快照 diff | `iterations/<n>/diff.json` | `{schema_version, kind, payload}` | `snapshot_diff` | 无公共读取函数（写出时包信封） |
| 当前指针 | `iterations/current.json` | `{schema_version, kind, payload}`，payload=`{"n": int}` | `current` | `current_snapshot`（返回 int / None） |
| 快照索引 | `iterations/history.json` | `{schema_version, kind, items}`，items=`[{...}]` | `history` | `load_history`（返回 list） |

落盘示例：

```json
{
  "schema_version": 1,
  "kind": "state",
  "payload": {"status": "awaiting_approval", "phase": "gate", "n": 1}
}
```

```json
{
  "schema_version": 1,
  "kind": "history",
  "items": [{"n": 1, "phase": "gate", "timestamp": "2026-12-25T03:00:00+00:00"}]
}
```

读取与拒绝规则（统一经 `store._unwrap_versioned`）：

- **v0 兼容**：裸对象（state/failure/snapshot/current）或裸 list（history）按 v0
  原样解包返回；读取不改写文件。
- **信封判别规则**：对象同时带 `schema_version` 且满足以下之一才判为 v1/未来信封：
  1. `kind` 属于已知框架信封 kind（`state` / `failure` / `snapshot_state` /
     `snapshot_diff` / `current` / `history`）；或
  2. 含 `payload` 或 `items` 正文字段。
  因此旧业务 state `{"schema_version": 7, "kind": "report"}`（非已知信封 kind 且无
  `payload`/`items`）仍按 v0 读取；而 `{"schema_version": 1, "kind": "state"}` 即使缺
  `payload` 也判为信封并被明确拒绝。
- **保留键冲突**：仅当业务 state 同时含 `schema_version` 且（`kind` 属于已知框架信封
  kind，或含 `payload` / `items` 正文字段）时才按信封解释（版本不符、kind 不符或载荷
  形状错误 → `StoreError`）。旧业务 state `{"schema_version": 7, "kind": "report"}` 仍按
  v0 可读；若业务 state 使用已知框架 kind 或 `payload` / `items` 组合，须在升级前迁移
  （改名避免保留键冲突）。
- **v1**：`schema_version == 1` 且 `kind` 匹配、`payload`（history 为 `items`）类型正确
  时返回业务载荷。
- **明确失败**：信封标记存在但 `schema_version` 非整数 / 布尔、未知版本（含 `999`
  等更高版本与 `0`/负数）、`kind` 不符、缺 `payload`/`items`、载荷形状错误、损坏
  JSON、无效 UTF-8 → 抛 `StoreError`；原文件保留、不静默清空、不自动修复。
- **写入保护**：所有版本化对象在覆盖已有目标前执行同一信封校验与完整载荷语义校验
  （read 侧与写侧共用 `_validate_semantic_payload`：`current` 的 `n` 须为正整数、
  `history` 的 items 须全为对象）；若目标已是未知高版本、错 `kind`、坏载荷或损坏字节，
  直接 `StoreError` 且**不替换原文件**（读 v0 不写回；仅正常 save 才升级为 v1）；
  中断事务失败时保留 `.pending.json` 供恢复复检。
- **范围边界**：本轮只覆盖上表对象；`gate.json`、`entry.json`、`artifacts.json`、
  快照事务日志 `.pending.json` 等其它原子 JSON 保持原格式（`save_json_atomic` 仍是裸
  JSON 写入器）。DAG 的 `schema_version` 独立，不受此信封影响。

验证：`tests/test_persistence_schema.py` 覆盖 v0/v1 兼容矩阵、未知/非法版本、损坏
JSON 与各对象 roundtrip；`scripts/drill_side_effects.py` 的
`unknown_future_version_rejected` 改为调用真实 reader 演练。
