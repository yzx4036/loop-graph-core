## Verdict: **adjust**

### Findings

1. **P2 — 三份文档仍对未知 `kind` 的兼容边界表述冲突**

   实现和测试明确支持 `{"schema_version": 7, "kind": "report"}` 按 v0 读取；只有 `kind` 是已知框架 kind，或对象含 `payload` / `items` 时才判为信封。[store.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/store.py:256) [test_persistence_schema.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_persistence_schema.py:399)

   但三份文档的“保留键冲突”段把 `schema_version` 与 `kind` / `payload` / `items` 并用笼统写成信封冲突，读者可能据此认为未知 `kind` 单独出现也不可读。[MIGRATION.md](/E:/_Proj/LangGraphProj/loop-graph-core/docs/MIGRATION.md:741) [03-interfaces.md](/E:/_Proj/LangGraphProj/loop-graph-core/docs/design/03-interfaces.md:282) [ADR 19](/E:/_Proj/LangGraphProj/loop-graph-core/docs/design/19-persistence-side-effects-adr.md:138)

   建议把冲突条件统一改成：`schema_version` 搭配已知框架 `kind`，或搭配 `payload` / `items`。这也应同步用于迁移检查清单。

2. **P2 — `safe_path` 修复到位，但根路径解析失败没有对应回归测试**

   `base.resolve()` 已进入捕获 `OSError` / `RuntimeError` 的分支，因此这两类根路径解析异常会转成 `UnsafePathError`。[store.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/store.py:892)

   当前测试覆盖保留文件名和正常路径，没有覆盖根路径解析失败，例如符号链接环或受控的 `resolve()` 异常。[test_store_robustness.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_store_robustness.py:539)

### 已核对

- v0 边界测试覆盖了 `schema_version` 搭配普通业务字段、未知 `kind`，以及已知框架 kind、`payload` / `items` 标记。
- `_guard_versioned_write` 复用 `_validate_semantic_payload`；`current.n` 和 history item 校验都有写保护测试，失败时检查目标字节保留。snapshot 与 rollback 的失败用例也检查了 `.pending.json` 保留。[test_persistence_schema.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_persistence_schema.py:438) [test_persistence_schema.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_persistence_schema.py:474)

本轮未运行测试；按只读方式检查了实现、文档和现有测试。范围内未发现其他运行时回归。