# Coding Result：plugin generic-demo（#79 / 迭代 39）

## 1. 改动文件清单

仅改白名单 6 文件（`src/` 零改动）：

- `examples/full_demo/commands/plugin.py`：新增 `generic-demo` 子命令与私有辅助，旧 `plugin demo` 路径（`_cmd_demo`、`_PLUGIN_TEMPLATE`、`_write_plugin`、`_demo_dag`、`_invoke_with_registry`、`demo` 注册行）零改动。新增函数/类/常量：
  - `_GENERIC_PY_TEMPLATE`、`_DECL_MANIFEST`
  - `_expect`、`_write_python_plugin`、`_write_greet_template`、`_write_declarative_plugin`、`_write_widget_plugin`
  - `_read_allowlist_file`、`_write_allowlist_file`、`_reset_scenario_home`
  - `_single_node_dag`、`_decl_dag`、`_invoke`、`_capture_error`
  - `class _WidgetPluginLoader`（`format_id="widget"`，支持 `can_load` / `read_pinned` / `read_pinned_parsed` / `inspect` / `load`）
  - `_cmd_generic_demo`（S1–S6 全场景，闭环 `emit_json`）
  - `register()` 内字面量 `sub.add_parser("generic-demo", ...)` + `set_defaults(func=_cmd_generic_demo)`，无 `if` 分支。
- `examples/full_demo/DEMO_COVERAGE.json`：在 `plugins-cli` 之后新增 `plugins-general` area（modules 6 个公开插件模块、demo `python -m full_demo plugin generic-demo`、test `tests/test_full_demo.py`、test_selector `tests/test_full_demo.py::test_plugin_generic_demo_end_to_end`、demo_files `examples/full_demo/commands/plugin.py`）；既有 area 零改动。
- `tests/test_full_demo.py`：新增 `test_plugin_generic_demo_end_to_end`、`test_plugin_generic_demo_explicit_home_is_reusable`、`test_plugin_generic_demo_temp_home_cleaned_without_explicit_home`（复审可选回归项；追加于旧 plugin demo 测试后，旧用例断言未改）。另为通过既有元测试 `test_every_cli_leaf_has_test_and_demo_coverage` 做两处必要最小同步（详见 §5）。
- `docs/test-matrix.md`：插件行补充通用 loader/声明式与新 demo 命令（链 `tests/test_plugins_declarative.py`、`test_plugin_generic_demo_end_to_end`、D16 `plugins-general`）；full_demo 行顺带提及「通用插件 demo」。
- `docs/plugins.md`：§8 追加「通用插件系统验收演示（v0.10.0+）」小节（命令块 + 覆盖说明 + `[ADR 22](design/22-plugin-loader-declarative-adr.md)` 链接），旧 `plugin demo` 段落保留。
- `docs/.threeforge/tasks/20261229-iter39-issue79-acceptance-demo/coding-result.md`：本文件。

## 2. 白名单核对

`git status --short` 原始输出：

```
 M .gitignore
 M docs/plugins.md
 M docs/test-matrix.md
 M examples/full_demo/DEMO_COVERAGE.json
 M examples/full_demo/commands/plugin.py
 M tests/test_full_demo.py
?? docs/.threeforge/spec-pointer.md
?? docs/.threeforge/tasks/20261229-iter39-issue79-acceptance-demo/
```

- `.gitignore`、`docs/.threeforge/spec-pointer.md` 为本任务开始前工作区既有状态（coder 未改动）；
  `docs/.threeforge/tasks/.../` 为任务目录，含本文件。
- 本次实际改动仅白名单 5 个仓内文件 + 本任务目录内 `coding-result.md`（`examples/full_demo/commands/plugin.py`、`examples/full_demo/DEMO_COVERAGE.json`、`tests/test_full_demo.py`、`docs/test-matrix.md`、`docs/plugins.md`）。
- **`src/` 零改动**：`git diff --stat -- src/` 输出为空。`scripts/` 也未改。

## 3. 门禁读数

| 命令 | 结果 |
|---|---|
| `$env:PYTHONPATH='src'; python -m pytest -q` | `1403 passed, 34 skipped in 135.59s (0:02:15)` |
| `python -m ruff check .` | `All checks passed!` |
| `python -m mypy src` | `Success: no issues found in 46 source files` |
| `python scripts/check-compatibility.py` | `compatibility ok: baseline-v0.7.0.json (0.7.0, 33 modules)` / `compatibility ok: baseline-v0.8.0.json (0.8.0, 37 modules)` |
| `python scripts/check-demo-sync.py` | `PASS: demo sync ok (44 public modules, 18 areas; scope=loop-graph-core only)` |
| `$env:PYTHONPATH='src;examples'; python -m full_demo plugin demo` | exit=0；`status=ok`；`v1_output=hi:v1`；`after_reload_output=hi:v2` |
| `$env:PYTHONPATH='src;examples'; python -m full_demo plugin generic-demo` | exit=0；`status=ok`；`template_file_escape=PATH_ESCAPE`；`mixed_builtin_entry=python`；`legacy_applied=["generic-py"]`；无 `--home` 时临时 home 已清理（`temp_home_exists=False`） |

定向回归：`$env:PYTHONPATH='src'; python -m pytest -q tests/test_full_demo.py -k "plugin"` → `6 passed, 106 deselected in 3.24s`。

## 4. 契约字段实测（`plugin generic-demo` 关键读数）

- `loaders.default_format_ids == ["python", "declarative"]`
- `loaders.detect_plugin_format == {"python_dir": "python", "declarative_dir": "declarative", "unmarked_dir": "python"}`
- `loaders.loader_for_format == {"python": "python", "declarative": "declarative"}`
- `loaders.unknown_format == {"error_type": "PluginValidationError", "code": "VALIDATION"}`
- `loaders.detect_loader == {"python_dir": "python", "declarative_dir": "declarative", "widget_dir": "widget"}`
- `loaders.multi_entry_conflict == {"error_type": "PluginValidationError", "code": "VALIDATION"}`（内置与自定义 loader 两次探测都抛错）
- `python_plugin == {"name": "generic-py", "format": "python", "node_type": "generic_py_echo", "state": "enabled", "output": "py:hi"}`
- `declarative_plugin.outputs == {"greeting": "hello hi", "prompt": "prompt:hello hi", "messages": [{"role": "user", "content": "prompt:hello hi"}], "echo_text": "hello hi", "verdict": "yes"}`；`node_types == ["decl_greeting", "decl_map", "decl_prompt", "decl_verdict"]`
- `allowlist.legacy_no_format == {"allowlist_entry_had_format": false, "applied": ["generic-py"], "skipped": [], "failures": [], "output": "py:hi"}`
- `allowlist.explicit_format_mismatch == {"error_type": "PluginValidationError", "code": "VALIDATION"}`
- `declarative_hot_swap == {"integrity_gate": {"error_type": "PluginIntegrityError", "code": "INTEGRITY"}, "after_refresh_before_reload_output": "hello hi", "after_reload_output": "hello hi v2", "old_graph_preserved": {"after_reload": "hello hi"}}`
- `declarative_security.template_file_escape == {"error_type": "PluginPathError", "code": "PATH_ESCAPE"}`
- `declarative_security.duplicate_key == {"error_type": "PluginValidationError", "code": "VALIDATION"}`
- `declarative_security.resource_limit == {"error_type": "PluginValidationError", "code": "VALIDATION", "limit": "DECLARATIVE_MAX_YAML_LINES"}`
- `custom_loader.mixed_builtin_entry == "python"`
- `custom_loader.ambiguity == {"error_type": "PluginValidationError", "code": "VALIDATION"}`
- `custom_loader.after_reload_output == "widget:hi v2"`、`old_graph_preserved.after_reload == "widget:hi"`、`coexists_builtin_python == {"inspect_format": "python", "output": "py:hi"}`

输出顶层键与 `architecture.md §4` 逐键一致，未出现契约外键。

## 5. 与 architecture.md 的偏差

1. **必要的元测试同步（`tests/test_full_demo.py` 内既有测试的注册表条目，非旧 demo 断言）**：
   - 既有 `test_every_cli_leaf_has_test_and_demo_coverage` 把真实 argparse 叶子与硬编码清单比对，新增 `plugin generic-demo` 叶子后原样必红；已在 `test_coverage` 增补 `("plugin", "generic-demo"): ("test_plugin_generic_demo_end_to_end",)`。
   - 同测试的 `actual - intentionally_not_in_demo == called_by_demo` 要求新叶子要么进入 `full_demo/commands/demo.py:steps()`，要么加入 `intentionally_not_in_demo`。`examples/full_demo/commands/demo.py` 不在本任务白名单（architecture §1.2 仅允许 6 文件），故最小改动为把 `("plugin", "generic-demo")` 加入 `intentionally_not_in_demo`（generic-demo 是临时 home 自包含验收演示，不并入聚合总剧本 `demo`）。
   - 既有 `test_plugin_demo_*` 两个旧用例与 `run_demo`/`run_cli` 均未改。
2. **`_invoke` 签名微调**：architecture §2.3 表写 `_invoke(manager, dag, state)` 但 §5 又规定其只返回 `compiled`（调用方 `.invoke(state)`），`state` 形参无处可用。实现为 `_invoke(manager, dag)` → 返回已编译图；调用方统一 `compiled.invoke(state)`，行为契约一致（旧图保留用同一 compiled 对象 reload 后再 invoke）。
3. 无其它偏差：`template_file` 逃逸按实测 `PATH_ESCAPE` 断言；`unmarked` 目录按兼容语义回退 `"python"`；坐标形态与 §4 一致。

## 6. 未决问题

无。

## 7. 复审修复记录（Codex 首轮 `adjust`）

- **R1（P2，测试锁定契约）**：`tests/test_full_demo.py::test_plugin_generic_demo_end_to_end` 增加顶层键精确集合断言 `{"status","home","loaders","python_plugin","declarative_plugin","allowlist","declarative_hot_swap","declarative_security","custom_loader"}`（与 architecture.md §4 一致）及 `payload["home"] == str(tmp_path / "home")`。
- **R2（P2，demo 自身 fail closed）**：`examples/full_demo/commands/plugin.py::_cmd_generic_demo` 的 S3 legacy 段新增 `_expect(legacy_skipped == [], ...)`，与 `applied`/`failures` 断言同组校验。
- **可选（已补）**：新增 `tests/test_full_demo.py::test_plugin_generic_demo_temp_home_cleaned_without_explicit_home`，经 `run_cli("plugin", "generic-demo")`（无 `--home`）断言 exit 0、`status=="ok"` 且 `payload["home"]` 指向的临时目录在命令结束后已不存在。
- 修复后全量门禁读数见 §3（`pytest -q` → `1403 passed, 34 skipped`）。
