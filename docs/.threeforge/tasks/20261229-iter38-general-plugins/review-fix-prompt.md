# 定向复审：迭代 38 (#78 #77 #76) 对 Codex no-go 修复的复核

## 背景
上一轮 Codex 对 commit 21c7312 判 no-go，列出 5 个 must_fix（F-01..F-05）+ 1 个 optional（O-01）。
仓库工作区（基于 21c7312 的未提交改动）已由 coder 修复，请对**当前工作区 diff**做定向对抗复审。

## 如何看改动
- `git diff 21c7312 -- src/loop_graph_core/plugins tests/test_plugins_declarative.py docs/plugins.md`
- 上一轮审查结论在 `docs/.threeforge/tasks/20261229-iter38-general-plugins/verdict.json`（也可参考 review-result.md）。

## 必须逐项核验（F-01..F-05 + O-01）
对每一项：
1) 原 finding 是否真正闭环（不是只补测试/只文档化）；
2) 是否引入新的兼容性破坏（ADR 20：Python 插件、公开 API、CLI、错误码、allowlist 旧格式、热插拔/旧图语义）、安全回归或测试盲区；
3) 特别检查：
   - F-01 同目录唯一入口标记规则是否在 detect_plugin_format / 各 loader read_pinned / manager 全路径一致（目录 vs 直接文件 vs allowlist 存的 root）；
   - F-02 无内置标记目录是否真的交给所有注册 loader.can_load，歧义 fail-closed，且旧 NOT_FOUND 语义不误伤；自定义 loader 在 enable/sync/reload/inspect 全生命周期是否走对 loader（allowlist format）；
   - F-03 fd 级 no-follow + fstat 身份校验 + post 检查是否覆盖 manifest 与所有模板，是否仍存在可用路径替换绕过、Windows 退化分支是否安全；
   - F-04 上限是否真能在解析/读取前或有限内存内拒绝（含 YAML 行数/深度、JSON 递归、condition 深度、节点/文件/包总量），错误码是否稳定 VALIDATION；
   - F-05 allowlist 显式 format 在 sync/reload/enable 的分派、未知格式、格式不匹配、旧条目缺失 format 是否都正确，metadata 比较与记录状态是否一致；
   - O-01 JSON 重复 key 拒绝（顶层+嵌套）。
4) 检查新增测试是否真正锁定行为、是否存在只测实现细节或漏掉断言。

## 已知门禁（main 已跑，可复核）
- pytest plugins 三文件：167 passed
- ruff / mypy / check-compatibility / check-demo-sync：通过
- 完整 pytest：由 main 另行确认

## 输出
输出复审结论（markdown），并附 verdict JSON：
{"verdict":"go|adjust|no-go","resolved":[...],"remaining_must_fix":[{"id","severity","file:line","issue","expected","verify","falsify"}],"new_findings":[...],"optional":[...]}
只报告真实可复现/可论证的问题；不要重复上一轮已修复项除非确实未闭环。
