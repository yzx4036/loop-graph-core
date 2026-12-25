verdict: **adjust**

findings:

1. **P1 — v0 state 的兼容边界未在迁移文档中说清**  
   **file:line:** [store.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/store.py:223)、[MIGRATION.md](/E:/_Proj/LangGraphProj/loop-graph-core/docs/MIGRATION.md:731)、[19-persistence-side-effects-adr.md](/E:/_Proj/LangGraphProj/loop-graph-core/docs/design/19-persistence-side-effects-adr.md:127)

   **问题：** `schema_version` 单独出现时可作为业务字段读取；但只要 state 同时含 `kind`、`payload`、`items` 中任意一个，就会被判为信封。旧 state 如 `{"schema_version":7,"kind":"report"}` 会因 kind 不符而拒绝读取。ADR §8 有保留键说明，但迁移指南和接口文档把 v0 简写成“无 `schema_version`”，容易让用户误以为带业务版本号也都兼容；专项测试只覆盖了 `schema_version` 加普通 `custom` 字段。

   **建议修法：** 在迁移指南和接口文档明确写出判别规则与冲突后果；若要承诺旧业务 state 任意键兼容，需要增加可消歧的 envelope 标识或明确的迁移入口。

   **验证方式：** 为 `schema_version` 分别搭配 `kind`、`payload`、`items` 增加 v0 fixture，明确锁定预期读取或迁移行为，并同步核对公开文档。

2. **P2 — 写入保护未复用读取侧的完整载荷校验**  
   **file:line:** [store.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/store.py:199)、[store.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/store.py:211)、[store.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/store.py:1177)、[store.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/store.py:1244)

   **问题：** 覆盖前 guard 只检查外层是 dict/list。读取 `current.json` 还会校验 `n` 是正整数；读取 history 还会校验每个 item 是 dict。因而 `current` 的 payload 为 `{}` 或 `{"n":0}`、history 的 items 含非对象时，仍可能通过写保护。事务恢复路径直接调用 `_save_history` / `_save_versioned_object`，也没有补上这些语义检查，和文档“坏载荷拒绝覆盖”的承诺不一致。

   **建议修法：** 把各 kind 的完整载荷校验抽成共用函数，读取和覆盖前检查都调用它；拒绝时保持目标字节不变并保留事务日志。

   **验证方式：** 覆盖 `current` 的无效 `n` 和 history 的非对象 item，断言抛 `StoreError` 且原文件字节不变；再构造 pending snapshot/rollback 恢复用例，确认失败时目标与 `.pending.json` 均保留。

3. **P2 — `safe_path` 对根路径解析异常未统一包装**  
   **file:line:** [store.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/store.py:791)

   **问题：** candidate 的 `resolve()` 在 `try` 中，会把符号链接环等异常转换为 `UnsafePathError`；但 `base.resolve()` 在 `try` 外。根路径的父组件遇到链接环等解析错误时，可能直接抛出原始 `RuntimeError` / `OSError`，不符合路径错误统一为 `UnsafePathError` 的边界。

   **建议修法：** 将 `base.resolve()` 也放入同一异常包装分支。

   **验证方式：** 传入包含符号链接环的 root，断言 `safe_path` 抛 `UnsafePathError`；平台不支持创建链接时按现有测试约定跳过。

summary: **核心 v0/v1 读写路径基本成立，但兼容冲突说明、写前深层校验和根路径异常包装仍需调整。**