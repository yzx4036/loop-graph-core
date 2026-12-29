# 三锻 B 定向复审（第 2 轮）：R1 / R2 修复复核（#79 / 迭代 39）

## 背景
- 首轮 Codex 结论 `adjust`（见 `review-result.codex.md` / `verdict.json`）：S1–S6 主路径与自定义 loader 协议均真实；两处 P2 must_fix（R1 顶层 JSON 键集合与 home 精确值断言；R2 S3 `legacy_skipped == []` demo 自身断言）；1 项 optional（无 `--home` 临时 home 清理自动回归）。
- coder 已在同一白名单内修复，请对**当前工作区 diff**做定向复审。

## 如何看改动
- `git diff -- examples/full_demo/commands/plugin.py examples/full_demo/DEMO_COVERAGE.json tests/test_full_demo.py docs/test-matrix.md docs/plugins.md`
- 重点看 `tests/test_full_demo.py` 的 `test_plugin_generic_demo_end_to_end`、`test_plugin_generic_demo_temp_home_cleaned_without_explicit_home`，以及 `examples/full_demo/commands/plugin.py` 的 S3 `_expect(legacy_skipped == [], ...)`。

## 必须核验
1) **R1**：顶层键精确集合（9 键与 architecture.md §4 一致）与 `payload["home"] == str(tmp_path / "home")` 是否真实断言；添加/删除顶层字段或改动 home 是否会让测试红。
2) **R2**：S3 `legacy_skipped` 非空时 demo 自身是否 fail closed（不输出 status=ok、退出码非 0）；断言消息是否包含读数、是否没有吞异常。
3) **optional**：`test_plugin_generic_demo_temp_home_cleaned_without_explicit_home` 是否真实以子进程无 `--home` 运行命令并断言临时 home 已删除；是否污染真实 home；跨平台稳定性（Windows 路径）。
4) **回归抽查**：旧 `plugin demo` 零改动、`register()` 字面量无条件分支、`src/` 零改动、`DEMO_COVERAGE.json` 既有 area 未动、元测试例外仍正当；有无新 P1/P2 问题。

## 已知门禁（main / coder 已跑，可按需复核）
- `pytest -q` 1403 passed / 34 skipped；ruff、mypy（46 files）、check-compatibility、check-demo-sync（18 areas）全通过
- 旧/新 demo exit=0

## 输出
markdown 复审结论 + verdict JSON：
{"verdict":"go|adjust|no-go","resolved":[...],"remaining_must_fix":[...],"new_findings":[...],"optional":[...]}
若 R1/R2 闭环且无新 P1/P2，请明确给 `go`。
