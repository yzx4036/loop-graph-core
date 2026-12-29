# 迭代 39（#79）终验报告

> **两身体模式**：锻 C（main）与锻 A（architect/coder）同宿主；独立性由 L1 零 LLM 门禁、Codex 异构对抗、coder 的 git 写拒绝共同保证。

## 结论

**Go / completed**：`python -m full_demo plugin generic-demo` 已作为 v0.10.0 通用插件系统端到端验收演示落地，旧 `plugin demo` 契约零回归；Codex 定向复审最终 `go`，验收台账 9/9 pass，可提交并关闭 #79。

## 三锻执行记录

| 锻 | 执行者 | 产物 |
|---|---|---|
| 前段（写案） | `architect` + main 复审 | `task.json` / `status.json` / `requirements.md` / `architecture.md` / `implementation-plan.md` |
| A（编码） | `coder` | 5 个白名单文件 + `coding-result.md`（含首轮 adjust 修复记录） |
| B（异构对抗） | Codex `gpt-6-luna` / `max` | 首轮 `adjust`（R1/R2）→ `review-result.codex.md` / `verdict.json`；定向复审 `go` → `review-fix-result.codex.md` / `verdict-fix.json` |
| C（验收/提交） | `main` | `acceptance.json`（9/9 pass）、`gate-report.md`、本报告、提交与关闭 #79 |

## 交付要点

- `examples/full_demo/commands/plugin.py`：新增字面量注册 `plugin generic-demo` 与 `_cmd_generic_demo` / `_WidgetPluginLoader`，覆盖 S1–S6：
  - S1 `default_loaders` / `detect_plugin_format` / `loader_for_format` / `detect_loader` / 未知格式与多入口冲突；
  - S2 `PythonPluginLoader` 与 `DeclarativePluginLoader`（`template`/`prompt`/`map`/`if` + 模板文件）同级构图执行；
  - S3 allowlist 旧格式（无 `format`）经 `sync_from_disk` 加载，demo 自身断言 `applied`/`skipped`/`failures`；
  - S4 显式 `format` 不一致 `VALIDATION`；
  - S5 声明式安全门禁：重复 key `VALIDATION`、`template_file` 逃逸 `PATH_ESCAPE`、YAML 行数上限 `VALIDATION`；
  - S6 自定义 `PluginLoader`（`widget`）与内置 loader 共存、pinned 哈希热插拔与旧图保留、歧义 `VALIDATION`。
- `examples/full_demo/DEMO_COVERAGE.json`：新增 `plugins-general` area（D16），既有 area 零改动。
- `tests/test_full_demo.py`：新增 3 个测试（`test_plugin_generic_demo_end_to_end`、`test_plugin_generic_demo_explicit_home_is_reusable`、`test_plugin_generic_demo_temp_home_cleaned_without_explicit_home`），精确锁定 9 键顶层 JSON 契约、home 值、错误码与临时 home 清理；既有测试断言未改，仅对元测试做最小同步。
- 文档：`docs/test-matrix.md` 插件行与 `docs/plugins.md` §8，链接 ADR 22。

## 门禁证据（详见 `gate-report.md`）

- `pytest -q`：1403 passed, 34 skipped
- `ruff check .`：All checks passed!
- `mypy src`：Success: no issues found in 46 source files
- `check-compatibility.py`：v0.7.0 / v0.8.0 双基线 ok
- `check-demo-sync.py`：PASS（44 public modules, 18 areas）
- 旧 `plugin demo`：`ok / hi:v1 / hi:v2 / DISABLED`；新 `plugin generic-demo`：`ok`、9 键、`legacy skipped=[]`、临时 home 已清理
- `threeforge_check_task.py --strict`：PASS；`acceptance check --for-commit`：9/9 pass，可提交
