# 迭代 39 通用插件系统验收 demo（#79）

> 迭代：迭代 39 · 里程碑：v0.10.x 验收补强 · 版本列车：v0.10.x（基线：已发布 v0.10.0）
> 票：#79

## 背景

v0.10.0 已发布，通用插件加载抽象与声明式插件（#78 / #77 / #76）已合入并由 ADR 22 定稿。但 `examples/full_demo` 里能直接跑的插件 demo 仍停留在 v1 单文件 Python 插件范围：只演示热插拔与停用，用户和验收者无法用一条命令看到 loader 注册表、声明式插件（四种 kind）、allowlist 旧格式兼容、显式 `format` 一致性、声明式安全门禁、自定义 `PluginLoader` 共存这些 v0.10.0 新增能力；D16 静态门禁只查「模块已登记 / 命令可解析 / 测试选择器存在」，检不出行为覆盖缺口。

本任务为 #79 落地：新增 `python -m full_demo plugin generic-demo` 端到端验收 demo + 总剧本测试 + 覆盖清单登记 + 文档同步；不改动 v1 的 `plugin demo` 契约。

## 基线事实（侦察记录，带 file:line）

### 已发布状态与设计真源

- v0.10.0 已发布；#78 / #77 / #76 已关闭；ADR 22 在 `docs/design/22-plugin-loader-declarative-adr.md`（§1 结论表 1-18 行、§2 通用插件系统 20-44 行、§4 声明式 52-59 行、§5 安全模型 61-80 行、§6 allowlist 86-88 行、§7 兼容矩阵 90-100 行）。
- 兼容红线（ADR 20）：ADR 22 顶部第 4 行声明在 ADR 21 的 v1 语义之上做**增量扩展**，不改 v1 公开 API / CLI / 错误码 / allowlist 旧格式 / 热插拔与旧图代际语义。

### 旧 demo 的覆盖边界

- `examples/full_demo/commands/plugin.py:80-182` `_cmd_demo` 只演 v1 Python 单文件插件：写 `plugin.py` 模板（36-48）→ `PluginManager(home).enable` → v1 输出 → 改写 v2 → `reload` 被 pinned 哈希拒绝（INTEGRITY）→ 第二个 manager `enable(refresh=True)` 刷新磁盘 pinned → `reload` 切代际 → `disable` 后新构图 `DISABLED`。输出 JSON 契约见 151-178 行。
- `examples/full_demo/commands/plugin.py:185-190` `register()` 只注册了 `plugin demo` 一个叶命令，没有其他子命令。
- `examples/full_demo/DEMO_COVERAGE.json:151-168` `plugins` area 的 modules 含 6 个公开 plugins 模块（`plugins/__init__.py`、`declarative.py`、`errors.py`、`loader.py`、`manager.py`、`manifest.py`），但 `demo` 仍是 `python -m full_demo plugin demo`；`169-185` `plugins-task-orchestration` 是 PPT Python 插件 demo（`examples/full_demo/commands/ppt.py`，纯 `node_factory`）；`186-197` `plugins-cli` 是插件 CLI 的 `list`。
- 即 loader 注册表与声明式插件的模块虽然登记了 D16，但没有任何 demo 命令或总剧本实际演练其行为（本次要补的缺口）。

### D16 门禁的能力边界

- `scripts/check-demo-sync.py:24-26` 自述：只自动拦截「新增公开模块未登记」与「映射 / 命令 / 测试选择器失效」，语义行为覆盖靠 main 验收 + 总剧本。
- 命令目标静态解析 `check_demo_target`：`540-582`；full_demo 命令路径由 `_ArgparseInterp` 静态解析 `commands/<name>.py` 的 `register()`（`374-411`）；遇到 `ast.If` 条件分支即 `ambiguous=True` 失败关闭（`155-158`）；`add_parser` 首参必须是字面量字符串（`204-213`）。
- 测试选择器校验 `_check_test_selector`：`608-621`（`<test 文件>::<def test_...>` 必须真实存在）。
- 全局 `--home`：`examples/full_demo/common.py:32-41`（第 34 行 `--home`，第 35-40 行 `--engine`）。

### 通用插件系统可演练面（v0.10.0 实现）

- 公开导出：`src/loop_graph_core/plugins/__init__.py:29-40`（`PluginLoader`、`LoadedPlugin`、`PythonPluginLoader`、`DeclarativePluginLoader`、`default_loaders`、`detect_loader`、`detect_plugin_format`、`loader_for_format`、`PLUGIN_FORMAT_PYTHON`、`PLUGIN_FORMAT_DECLARATIVE`）。
- `default_loaders()` = `[PythonPluginLoader(), DeclarativePluginLoader()]`：`plugins/loader.py:441-443`；`loader_for_format` 未知格式 `VALIDATION`：`450-457`；`detect_plugin_format`：`241-254`；`detect_loader`：`460-516`（无内置标记目录交给**非内置**自定义 loader 的 `can_load` 探测，`>1` 个匹配 `VALIDATION`：`475-493`；硬错误不被自定义 loader 掩盖：`470-472`）。
- 唯一入口标记：`plugins/manifest.py:431-447`（`plugin.py` / `plugin.yaml` / `plugin.json` 多标记即 `VALIDATION`）；探测实现在 `loader.py:123-238`。
- `PythonPluginLoader`（`format_id="python"`）：`loader.py:260-331`；`DeclarativePluginLoader`（`format_id="declarative"`）：`loader.py:346-435`。
- `PluginManager(home, *, app_dir=".loop-graph-core", loaders=None)`：`plugins/manager.py:183-206`（重复 `format_id` 构造期 `VALIDATION`：`198-201`）；按 allowlist 条目分派 loader：`217-253`（显式 `format` 与路径实际格式不一致 `VALIDATION`：`237-243`；显式 format 与读取格式不一致 `VALIDATION`：`248-252`；硬错误不被显式 format 掩盖：`244-246`）；`enable` 写 allowlist 时带 `format`：`606-609`。
- allowlist 文件 `<home>/.loop-graph-core/plugins.json`（`manager.py:73,366-374`），结构 `{"version":1,"enabled":{name:{path,sha256[,format]}}}`（读：`376-435`，`format` 可缺省；写：`437-459`）。
- 同步入口 `sync_from_disk()`：`manager.py:960-964`；结果 `SyncResult(applied, skipped, failures)`：`manifest.py:301-306`；`format=None` 条目走路径自动检测（`manager.py:222-223`）。
- 声明式：kind 白名单 `template` / `prompt` / `map` / `if`：`plugins/declarative.py:51`；资源上限常量：`54-60`（`DECLARATIVE_MAX_NODES=256`、`DECLARATIVE_MAX_YAML_LINES=4096` 等）；YAML 重复 key 拒绝：`187-188`；模板文件引用校验 `template_file`：`declarative.py:612,807` → `manifest.py:450-465`；`read_pinned_declarative` 哈希覆盖 manifest + 引用模板：`declarative.py:1409-1483`。
- 稳定错误码默认值：`plugins/errors.py:92-95`（`PluginValidationError` → `VALIDATION`）、`107-110`（`PluginPathError` → `PATH_ESCAPE`）、`152-155`（`PluginIntegrityError` → `INTEGRITY`）。
- 测试辅助 `run_demo(home, *args)` = `python -m full_demo --home HOME ...`：`tests/test_full_demo.py:128-130`（子进程 `PYTHONPATH` 含 `src` 与 `examples`：`54-60`）。

> 实测口径校正（main 口述 vs 实现）：`template_file: ../escape.md` 触发的是 `_validate_relative_entry`（`manifest.py:450-465`）→ `PluginPathError`，`exc.code == "PATH_ESCAPE"`，**不是** `VALIDATION`（`errors.py:107-110`）。demo 与测试断言以实测 `PATH_ESCAPE` 为准，输出如实记录（architecture.md §5 已固化）。

### 必须保持不破坏的现有测试

- `tests/test_full_demo.py:1124-1147` `test_plugin_demo_hot_swap_and_disable`（逐字段断言旧 demo 输出 JSON）。
- `tests/test_full_demo.py:1150-1157` `test_plugin_demo_explicit_home_is_reusable`（同 `--home` 重跑仍成功）。

### 文档漂移点

- `docs/test-matrix.md:23` 插件行只写 v1 范围（「plugins（核心+CLI+热插拔）」），未提通用 loader / 声明式 / 通用 demo。
- `docs/plugins.md:241-249` §8 只介绍 `python -m full_demo plugin demo` 一条命令。

## 范围

- `examples/full_demo/commands/plugin.py`：`register()` 新增字面量 `sub.add_parser("generic-demo", ...)`；新增 `_cmd_generic_demo` 与私有辅助（写插件文件 / DAG 规格 / 最小自定义 `PluginLoader` / 错误捕获）；旧 `demo` 路径（`_cmd_demo`、模板、输出 JSON）保持原样。
- `examples/full_demo/DEMO_COVERAGE.json`：新增 area `plugins-general`（modules 同 `plugins` 的 6 个模块；`demo="python -m full_demo plugin generic-demo"`；`test="tests/test_full_demo.py"`；`test_selector="tests/test_full_demo.py::test_plugin_generic_demo_end_to_end"`；`demo_files` 含实际改动的 demo 文件）；既有 area 一字不改。
- `tests/test_full_demo.py`：新增总剧本测试 `test_plugin_generic_demo_end_to_end`、`test_plugin_generic_demo_explicit_home_is_reusable`（可再加同族用例，但不得改既有用例与断言）。
- `docs/test-matrix.md`：插件行补充通用插件系统与新 demo 命令；full_demo 行可顺带提及通用插件 demo。
- `docs/plugins.md`：§8 增加 `generic-demo` 说明，并引用 `design/22-plugin-loader-declarative-adr.md`。

## 非目标

- 不改 `src/` 下任何文件（含 `plugins` 包）：不修 bug、不改错误码、不加公开 API。
- 不改动旧 `plugin demo` 的行为、输出 JSON 字段与既有断言；不删除/改写既有测试。
- 不新增第三方依赖、不联网、不碰真实用户 home 的 allowlist。
- 不改 `loop_graph_core.plugins` CLI、不改其他 full_demo 子命令、不改 `scripts/` 门禁脚本。
- 不把 demo 写成框架能力实现：demo 只负责演练与断言，能力正确性由 `src` 侧既有测试负责。

## 验收口径

- [ ] **旧 demo 零回归**：`python -m full_demo plugin demo` 输出 JSON 契约与改动前逐字段一致；`tests/test_full_demo.py::test_plugin_demo_hot_swap_and_disable` 与 `::test_plugin_demo_explicit_home_is_reusable` 原样通过（断言未改）。
- [ ] **新命令契约**：`python -m full_demo plugin generic-demo` 退出码 0、stdout 为单个 JSON 对象、`status == "ok"`；无 `--home` 时在临时目录自包含运行并清理；有 `--home` 时可重复执行成功。
- [ ] **loader 注册表（a）**：输出 `loaders.default_format_ids == ["python","declarative"]`；`loaders.detect_plugin_format` 三分支（python 目录 / declarative 目录 / 无标记目录回退 `"python"`）；`loaders.loader_for_format`（python、declarative）与未知格式 `VALIDATION`；`loaders.detect_loader` 分别选中内置与自定义 loader。
- [ ] **双 loader 同级构图（b）**：Python 插件（`plugin.py`，`node_factory`）与声明式插件（`plugin.yaml` + 模板文件，覆盖 `template` / `prompt` / `map` / `if` 四种 kind）同级经 `compose_registry → build_graph → compile_graph → invoke`，输出可断言读数（见 architecture.md §4 契约）。
- [ ] **allowlist 兼容与显式 format（c）**：无 `format` 的旧 allowlist 条目经 `sync_from_disk()` 能加载生效；显式 `format` 与实际格式不一致 → `VALIDATION`；同目录多入口标记（`plugin.py` + `plugin.yaml`）冲突 → `VALIDATION`。
- [ ] **声明式 pinned 哈希（d）**：模板文件漂移后 `reload` → `INTEGRITY`；磁盘 refresh 后、演示 manager 自己 `reload` 前新构图仍旧值；`reload` 后新构图输出新值，且旧已编译图仍输出旧值（代际保留）。
- [ ] **声明式安全门禁（e）**：重复 key → `VALIDATION`；`template_file` 路径逃逸 → `PATH_ESCAPE`（实测口径，见基线事实校正）；资源上限超限（超过 `DECLARATIVE_MAX_YAML_LINES` 或 `DECLARATIVE_MAX_NODES`）→ `VALIDATION`。
- [ ] **自定义 loader（f）**：注入 `format_id` 非内置的最小 `PluginLoader`，`detect_loader` 选中它；与内置 loader 共存完成 `inspect_path` / `enable` / `reload`（旧图保留）；两个自定义 loader 同时认领同一目录 → `VALIDATION`；混合内置入口目录不被自定义 loader 掩盖（`detect_loader` 仍对多内置标记报 `VALIDATION`）。
- [ ] **覆盖清单（D16）**：`python scripts/check-demo-sync.py` PASS；`plugins-general` area 四要素（modules / demo / test / test_selector）齐全；既有 area 的 `demo` 字符串未变。
- [ ] **总剧本测试**：`test_plugin_generic_demo_end_to_end` 与 `test_plugin_generic_demo_explicit_home_is_reusable` 全绿（断言见 architecture.md §8）。
- [ ] **文档同步**：`docs/test-matrix.md:23` 插件行与 `docs/plugins.md` §8 已更新并引用 `docs/design/22-plugin-loader-declarative-adr.md`。
- [ ] **全量门禁绿**：`pytest -q`、`ruff check .`、`mypy src`、`scripts/check-compatibility.py`、`scripts/check-demo-sync.py`、旧 demo、新 demo 全部通过（命令见 implementation-plan.md §2）。
- [ ] **白名单未越界**：改动文件仅限 architecture.md §1 所列 6 个（`coding-result.md` 在内），`src/` 零改动。

## DoD

验收通过 → 按 #79 提交 → 台账回填（main 负责 `TODO.md`） → `status.json` 置 `completed`。
