# Code Review Task: 迭代 38 (#78 #77 #76) 通用插件系统 + node_factory 迁移 + 声明式节点插件

## 目标
对 commit 21c7312（main, loop-graph-core）做 Codex 对抗审查。

## 变更范围
- src/loop_graph_core/plugins/loader.py (新增)
- src/loop_graph_core/plugins/declarative.py (新增)
- src/loop_graph_core/plugins/manifest.py
- src/loop_graph_core/plugins/manager.py
- src/loop_graph_core/plugins/cli.py
- src/loop_graph_core/plugins/__init__.py
- tests/test_plugins_declarative.py (新增)
- docs/plugins.md, docs/plugins-migration.md, docs/modules.md, docs/handbook/02-develop-plugin.md, docs/MIGRATION.md, examples/full_demo/DEMO_COVERAGE.json

## 必查点（按风险）
1. **兼容性（ADR 20）**：现有 Python node_factory 插件、Plugin/PluginManager/CLI 签名与默认行为、allowlist 旧格式、热插拔/旧图保留是否破坏。
2. **安全**：declarative loader 是否存在任意代码执行/动态 import/eval/路径逃逸/模板注入；template/map/if 白名单是否可绕过；未声明文件/符号链接/TOCTOU/hash 漂移处理。
3. **正确性**：loader 分派、hash 覆盖（manifest+引用模板）、allowlist format 字段读写、reload/disable/enable 代际与锁序、inspect 不执行代码、validate 执行语义。
4. **CLI 契约**：0/1 退出码、JSON 形状、错误码稳定性、watch/test 对声明式包的行为。
5. **测试缺口**：缺少的反例（恶意 YAML、超大文件、冲突 manifest、format 混淆、并发 reload、未知 loader）。

## 已知门禁结果
- pytest: 1375 passed, 34 skipped
- ruff/mypy/check-compatibility/check-demo-sync: 全通过

## 输出
写 `review-result.md`（findings，含 severity/file:line/问题/证据/修复建议）和 `verdict.json`（{"verdict":"go|adjust|no-go","must_fix":[...],"optional":[...]}）。
每个 must_fix 必须带 file:line、expected、verify、falsify。
