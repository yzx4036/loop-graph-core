# 复审结论：**go**

N-02 与 N-03 已闭环；前轮修复抽查未见回退，也未发现新的 P1/P2 问题或 ADR 20 兼容破坏。

- **N-02 — 已解决。** [declarative.py](E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/declarative.py:111) 先将 CRLF、CR 归一为 LF，再只排除末尾换行产生的一个 split 哨兵；额外尾随空行仍计数，没带末尾换行时按分割行数计数。原始 `self.lines` 保持不变，parser 行为未被改写。空文件仍按空内容报 `VALIDATION`。
  
  [边界测试](E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_declarative.py:1746) 确实检查了 4097 条物理行带末尾换行时拒绝，以及 4096 条物理行带末尾换行时通过；也覆盖了无末尾换行的边界。CRLF、CR 和多尾随空行未见单独用例，但其计数行为符合上述归一化及哨兵规则。

- **N-03 — 已解决。** [detect_loader](E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/loader.py:460) 对 custom-only 注册表中无 loader 认领的无标记目录返回 `NOT_FOUND`；测试还确认默认注册表下 `inspect_path`、`enable` 最终仍返回 `NOT_FOUND`，而已认领的 custom loader 保持可选中并通过完整生命周期测试。默认注册表的 `detect_loader` 会保留 Python loader 兼容回退；实际读取无入口目录时仍报 `NOT_FOUND`。这与 [文档描述](E:/_Proj/LangGraphProj/loop-graph-core/docs/plugins.md:136) 的插件操作结果一致。

- **前轮抽查。** F-01 的混合入口直传拒绝及 custom-only 正常加载、F-03 的同 fd 身份校验与无 inode 失败关闭、F-05 的显式 format 校验及修复后重试、N-01 的公开无标记目录兼容语义均仍有对应实现和回归覆盖。

已知门禁按你提供的结果记录：插件三测试文件 175 passed，ruff、46 files mypy、v0.7.0/v0.8.0 compatibility 与 demo sync 均通过；本次未重跑。

```json
{
  "verdict": "go",
  "resolved": [
    "F-01",
    "F-02",
    "F-03",
    "F-04",
    "F-05",
    "N-01",
    "N-02",
    "N-03",
    "O-01",
    "O-02"
  ],
  "remaining_must_fix": [],
  "new_findings": [],
  "optional": []
}
```