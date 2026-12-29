# 第三轮定向复审：迭代 38（#78 #77 #76）对第二轮 no-go 的修复复核

## 背景
- 第一轮 Codex 判 no-go（F-01..F-05 + O-01），已修并复审。
- 第二轮 Codex 结论在 `docs/.threeforge/tasks/20261229-iter38-general-plugins/verdict-fix.json`（review-fix-result.codex.md）：F-02/F-04/O-01 已闭环；剩 F-01、F-03、F-05 未闭环，新发现 N-01，optional O-02。
- 工作区（基于 commit 21c7312 的未提交改动）已再次修复，请对**当前工作区 diff**做第三轮对抗复审。

## 如何看改动
- `git diff 21c7312 -- src/loop_graph_core/plugins tests/test_plugins_declarative.py docs/plugins.md`
- 对比上一轮结论文件逐项验证是否真正闭环。

## 必须逐项核验
1) **F-01**：非标准直接文件必须先检查父目录内置入口标记；混有 plugin.py+plugin.yaml 的目录下 custom.marker 直接文件/目录/allowlist sync 都 fail closed；custom-only 目录仍可加载；`_read_pinned_for_entry` 不再吞硬错误。
2) **F-03**：`_stat_identity` 不得用元数据兜底（st_ino=0 fail closed）；Windows 稳定句柄身份校验与 reparse point 防护；manifest 与模板都覆盖；是否有新绕过。
3) **F-05**：rolled_back 跳过条件纳入 format，修正 format 后 sync 能重试成功。
4) **N-01**：公开 `detect_plugin_format` 对无内置标记已存在目录恢复 "python"，`PythonPluginLoader.can_load` 恢复 True，旧公开语义保持；同时 `detect_loader` 在 default+custom loader 注册表下仍能选 custom loader（不因 Python can_load=True 误判歧义），无 custom 时回退旧 NOT_FOUND 行为。
5) **O-02**：YAML 行数上限超限/边界测试覆盖。

另外做一轮整体回归检查：
- 是否引入 ADR 20 兼容破坏（公开签名/行为、CLI、错误码、allowlist 旧格式、热插拔/旧图语义）；
- 新增测试是否真锁定行为；
- 有无其他 P1/P2 新问题。

## 已知门禁（main 已跑）
- 插件三测试文件：174 passed
- ruff / mypy（46 files）/ check-compatibility（v0.7.0+v0.8.0）/ check-demo-sync：通过
- 完整 pytest 在跑（可不信，自己按需复核）

## 输出
输出复审结论 markdown + verdict JSON：
{"verdict":"go|adjust|no-go","resolved":[...],"remaining_must_fix":[...],"new_findings":[...],"optional":[...]}
每项 must_fix 必须带 file:line / issue / expected / verify / falsify；只报真实可复现或可论证的问题。
