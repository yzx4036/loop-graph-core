# 实施计划：plugin generic-demo（#79 / 迭代 39）

> 输入：`requirements.md`（验收口径）+ `architecture.md`（方案与 JSON 契约）。本文件给执行顺序、批次与门禁。
> 执行体：coder（只改白名单 6 文件；`src/` 零改动）。

## 1. 交付物与批次

| 批次 | 交付物 | 说明 |
|---|---|---|
| B1 | `examples/full_demo/commands/plugin.py` | 新子命令 `generic-demo` + 私有辅助 + `_WidgetPluginLoader`；旧代码不动 |
| B1 | `tests/test_full_demo.py` | 新增 `test_plugin_generic_demo_end_to_end`、`test_plugin_generic_demo_explicit_home_is_reusable` |
| B1 | `examples/full_demo/DEMO_COVERAGE.json` | 新增 `plugins-general` area（§architecture 7） |
| B1 | `docs/test-matrix.md`、`docs/plugins.md` | 插件行 + §8 说明 + ADR 22 链接 |
| B1 | `docs/.threeforge/tasks/20261229-iter39-issue79-acceptance-demo/coding-result.md` | 自述（见 §5） |

提交顺序（同批完成、一次验收）：先测试函数（名字要对上 `test_selector`）→ 再 DEMO_COVERAGE → 再文档 → 最后跑全量门禁。单次提交样式由 main 决定，coder 不做 git 写操作。

## 2. 门禁命令

在仓库根 `E:\_Proj\LangGraphProj\loop-graph-core` 下逐条执行，全部必须通过（输出留读数写进 `coding-result.md`）：

```powershell
$env:PYTHONPATH='src'; python -m pytest -q
python -m ruff check .
python -m mypy src
python scripts/check-compatibility.py
python scripts/check-demo-sync.py
$env:PYTHONPATH='src;examples'; python -m full_demo plugin demo
$env:PYTHONPATH='src;examples'; python -m full_demo plugin generic-demo
```

补充：

- `python -m full_demo plugin generic-demo` 手动跑时应看 `status: ok` 的单个 JSON；不带参数时不应在仓库内留下临时目录（`TemporaryDirectory` 自动清理）。
- 如需定向回归：`$env:PYTHONPATH='src'; python -m pytest -q tests/test_full_demo.py -k "plugin_demo or plugin_generic_demo"`（旧 4 个 plugin 相关测试 + 新 2 个）。
- `scripts/check-demo-sync.py` 期望输出：`PASS: demo sync ok (... areas; ...)`，area 数比改动前 +1。

## 3. 分步实施

### Step 0：读真源（不改文件）

读：`examples/full_demo/commands/plugin.py`、`examples/full_demo/common.py:32-41`、`src/loop_graph_core/plugins/__init__.py`、`loader.py`（`default_loaders` / `loader_for_format` / `detect_loader` / `detect_plugin_format`）、`manager.py`（`__init__` 的 `loaders`、`enable`、`reload`、`sync_from_disk`、`_read_allowlist` 路径）、`declarative.py:51-60,110-115,187-188,1409-1483`、`manifest.py:357-376,431-447,450-465,605-618`、`scripts/check-demo-sync.py:155-158,204-213,374-411,540-582,627-678`、`tests/test_full_demo.py:1124-1157`、`docs/.threeforge/tasks/20261229-iter39-issue79-acceptance-demo/{requirements,architecture}.md`。

### Step 1：`examples/full_demo/commands/plugin.py` 新增 generic-demo

1. 顶部 import 增补（按 lint 去重/排序；**实际用到才导**，未使用名会让 `ruff` F401 失败）：`json`、`from types import MappingProxyType, ModuleType`、`from datetime import datetime, timezone`、`from loop_graph_core.plugins import (LoadedPlugin, PluginError, PluginGeneration, PluginInfo, PluginIntegrityError, PluginLoader, PluginManager, default_loaders, detect_loader, detect_plugin_format, loader_for_format)`（已有 `NodeRegistrySnapshot/PluginDisabledError/PluginIntegrityError/PluginManager` 合并即可；`PythonPluginLoader` / `DeclarativePluginLoader` / `PLUGIN_FORMAT_*` 仅在确有使用时导入）、`from loop_graph_core.plugins.manifest import PinnedPlugin, check_expected_sha256, compute_plugin_sha256`、`from loop_graph_core.plugins.declarative import DECLARATIVE_MAX_YAML_LINES`。
2. 新增常量与私有辅助（architecture §5 通用件 + §2.3 表）：`_GENERIC_PY_TEMPLATE`、`_DECL_MANIFEST`（YAML 文本）、`_GREET_V1/_GREET_V2`、`_DECL_DAG_SPEC`、场景常量；`_write_python_plugin`、`_write_declarative_plugin`、`_write_widget_plugin`、`_reset_scenario_home`、`_read_allowlist_file` / `_write_allowlist_file`、`_invoke`、`_single_node_dag`、`_capture_error`、`_WidgetPluginLoader`（§6）。
3. 按 architecture §5 顺序实现 S1..S6，拼装 §4 的 JSON 并 `emit_json`。每一阶段用 `raise RuntimeError(...)` 守读数，不静默跳过。
4. 在 `register()` 中照 architecture §2.1 追加两行（`sub.add_parser("generic-demo", ...)` 字面量 + `set_defaults`）。
5. 自检：`ruff check examples/full_demo/commands/plugin.py`、跑 `python -m full_demo plugin generic-demo` 看 JSON 形状；**不要动** `_cmd_demo`、`_PLUGIN_TEMPLATE` 及 `demo` 注册行。

### Step 2：`tests/test_full_demo.py` 新增两个测试

按 architecture §8 原样落两个函数（放在 `test_plugin_demo_explicit_home_is_reusable` 之后）。先跑定向回归确认旧 4 个 plugin 用例与新 2 个全绿：
`$env:PYTHONPATH='src'; python -m pytest -q tests/test_full_demo.py -k "plugin"`。

### Step 3：`examples/full_demo/DEMO_COVERAGE.json` 增量

按 architecture §7 在 `plugins-cli` 之后插入 `plugins-general`；`python -c "import json; json.load(open('examples/full_demo/DEMO_COVERAGE.json', encoding='utf-8'))"` 校验合法，跑 `python scripts/check-demo-sync.py` 必须 PASS。

### Step 4：文档同步

按 architecture §9 改 `docs/test-matrix.md:23` 与 `docs/plugins.md` §8；确认链接 `design/22-plugin-loader-declarative-adr.md` 与现有写法一致。

### Step 5：全量门禁 + 收尾

1. 跑 §2 全部 7 条命令，记录读数。
2. 检查白名单：`git status --short` 只出现 §1.2 的 6 个文件（含 `coding-result.md`）；`src/` 无 diff。
3. 写 `coding-result.md`（§5）。
4. 更新 `status.json` 只由 main 负责（coder 不写 `status.json`、不写 `TODO.md`、不做 git 写操作）。

## 4. 失败与回退

| 现象 | 处理 |
|---|---|
| 某阶段断言失败（读数≠契约） | 先比对 `architecture.md §4/§5` 与 `src` 实际行为；若 `src` 行为与文档不符（例如错误码差异），**停在当前步骤**并在 `coding-result.md` 记录「命令 + 实际读数 + 期望 + 依据 file:line」，不要改断言硬凑、不要改 `src`。 |
| `enable` 重跑报 `INTEGRITY` | 检查是否漏了 `_reset_scenario_home`（architecture §3.2）；禁止用 `refresh=True` 掩盖。 |
| `check-demo-sync.py` FAIL：`未注册的完整命令路径` | 检查 `register()` 里 `add_parser` 首参是否字面量、是否误加 `if` 分支（`check-demo-sync.py:155-158`）。 |
| `check-demo-sync.py` FAIL：`test_selector 指向的测试函数不存在` | 测试函数名必须逐字 `test_plugin_generic_demo_end_to_end`，模块级 `def`、非 fixture。 |
| `check-demo-sync.py` FAIL：`未登记的公开模块` | 本任务不动 `src/`，若出现说明有越界改动，立即 `git checkout -- src/` 等价操作由 main 执行（coder 不跑 git 写），回报越界文件。 |
| `mypy src` / `check-compatibility` 失败 | 本任务不应触发；若失败先确认 `src/` 无改动（`git status --short src/` 为空），否则回报。 |
| Windows 下临时目录清理失败 | 确认 `_cmd_generic_demo` 的 `finally` 与旧 `_cmd_demo:180-182` 同构；不要用 `ignore_cleanup_errors` 之类掩盖。 |
| 无法在 3 次尝试内收敛 | `status.json` 由 main 置 `failed/rework`；`coding-result.md` 写清阻塞点、复现命令、已试过的修法。 |

硬禁止：改 `src/`、改 `scripts/`、改旧 demo 输出/断言、改既有 DEMO_COVERAGE area、删除/跳过测试、联网、`git add/commit/...`。

## 5. coding-result.md 要求

写在 `docs/.threeforge/tasks/20261229-iter39-issue79-acceptance-demo/coding-result.md`，**必须包含**：

1. **改动文件清单**：§1.2 六个文件中实际改了哪些 + 每个文件一句话摘要（含 `plugin.py` 新增的函数/类名清单）。
2. **白名单核对**：`git status --short` 原始输出（贴文本块）；显式写明「`src/` 零改动」。
3. **门禁读数**（§2 七条命令逐条：命令 + 结果，pytest 贴 passed/skipped 数，ruff/mypy/compat/demo-sync 贴最后一行或 PASS 摘要，两条 demo 贴退出码与 `status` 字段）。
4. **契约字段实测**：`python -m full_demo plugin generic-demo` 输出的关键字段值（尤其 `declarative_security.template_file_escape.code == "PATH_ESCAPE"`、`custom_loader.mixed_builtin_entry == "python"`、`allowlist.legacy_no_format.applied == ["generic-py"]`）。
5. **与 architecture.md 的偏差**：有偏差逐条列（字段名/读数/原因）；无偏差写「无」。
6. **未决问题**：无则写「无」。

## 6. 验收核对清单（main 验收时逐条打勾）

- [ ] `examples/full_demo/commands/plugin.py`：`_cmd_demo` 及旧常量/注册行**零 diff**；`register()` 有字面量 `sub.add_parser("generic-demo", ...)`；无 `if` 分支。
- [ ] `python -m full_demo plugin demo` 退出 0，JSON 字段与 `tests/test_full_demo.py:1124-1147` 断言一致（旧测试未改）。
- [ ] `python -m full_demo plugin generic-demo` 退出 0，输出与 architecture §4 契约一致（§8 测试覆盖）。
- [ ] `generic-demo` 无 `--home` 时不留临时目录；有 `--home` 时连跑两次均成功，且 `<home>/.loop-graph-core` 不存在。
- [ ] `DEMO_COVERAGE.json`：新增 `plugins-general` 四要素与 architecture §7 一致；既有 area 零 diff。
- [ ] `docs/test-matrix.md` 插件行、`docs/plugins.md` §8 已改并含 ADR 22 链接。
- [ ] `pytest -q` / `ruff check .` / `mypy src` / `check-compatibility.py` / `check-demo-sync.py` 全绿。
- [ ] `git status --short` 仅白名单 6 文件；`src/`、`scripts/` 无改动。
- [ ] `coding-result.md` 六节齐全、读数真实可复跑。
- [ ] 偏差处理：`template_file` 逃逸按实测 `PATH_ESCAPE`（非 `VALIDATION`）断言；其它偏差需在 `coding-result.md` 显式列出并由 main 裁决。
