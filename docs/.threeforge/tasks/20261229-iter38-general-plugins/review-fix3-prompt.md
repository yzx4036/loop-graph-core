# 第四轮定向复审：迭代 38（#78 #77 #76）对 N-02 / N-03 的修复复核

## 背景
- 第三轮结论在 `docs/.threeforge/tasks/20261229-iter38-general-plugins/verdict-fix2.json`：F-01..F-05、N-01、O-01、O-02 均已闭环；仅剩 N-02（P2 YAML 行数尾随换行 off-by-one）与 N-03（P3 custom-only 注册表无标记目录错误码与文档不一致）。
- 工作区（基于 commit 21c7312 的未提交改动）已再次修复，请对**当前工作区 diff**做最终定向复审。

## 如何看改动
- `git diff 21c7312 -- src/loop_graph_core/plugins tests/test_plugins_declarative.py docs/plugins.md`
- 重点看 declarative.py 的物理行数计算、loader.py 的 unmarked_dir 无匹配分支，以及对应测试。

## 必须核验
1) **N-02**：YAML 行数是否按物理行计数——4096 条物理行 + 末尾换行应通过；4097 条物理行 + 末尾换行应 VALIDATION；多尾随空行/CRLF/CR/无尾随换行/空文件行为合理且未破坏 parser；测试是否真实覆盖带末尾换行的边界。
2) **N-03**：仅注册 custom loader 且无 loader 认领无标记目录时是否返回 NOT_FOUND；默认注册表无 custom 认领仍 NOT_FOUND；custom 认领仍选中 custom；文档与实现是否一致。
3) 总体：确认前几轮修复未回退（快速抽查 F-01/F-03/F-05/N-01），无新 P1/P2 问题，无 ADR 20 兼容破坏。

## 已知门禁（main 已跑）
- 插件三测试文件：175 passed
- ruff / mypy（46 files）/ check-compatibility（v0.7.0+v0.8.0）/ check-demo-sync：通过

## 输出
输出复审结论 markdown + verdict JSON：
{"verdict":"go|adjust|no-go","resolved":[...],"remaining_must_fix":[...],"new_findings":[...],"optional":[...]}
若全部闭环且无新 P1/P2，请明确给 `go`。
