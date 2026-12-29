# 三锻 B 对抗审查：迭代 39 / #79（更新验收 demo 并测试验收通用插件系统）

## 范围与如何看改动
- 任务书与架构真源：`docs/.threeforge/tasks/20261229-iter39-issue79-acceptance-demo/{requirements.md,architecture.md,implementation-plan.md}`
- 本轮 diff：`git diff -- examples/full_demo/commands/plugin.py examples/full_demo/DEMO_COVERAGE.json tests/test_full_demo.py docs/test-matrix.md docs/plugins.md`
- 未提交；基于 v0.10.0（tag `v0.10.0`，HEAD `35d0ba5`，开发线 `0.11.0.dev0`）。`src/` 必须零改动，`.gitignore` 与 `docs/.threeforge/spec-pointer.md` 是与本任务无关的脏文件，忽略。

## 兼容与门禁红线
- ADR 20 / 22：不得改 `src/`；不得改旧 `python -m full_demo plugin demo` 的实现、输出 JSON 契约与既有断言（`test_plugin_demo_hot_swap_and_disable`、`test_plugin_demo_explicit_home_is_reusable`）。
- `examples/full_demo/commands/plugin.py` 的 `register()` 必须保持字面量 `add_parser("generic-demo", ...)`、无条件分支（D16 静态门禁要求）。
- `DEMO_COVERAGE.json` 只能新增 area `plugins-general`，既有 area 不改；`python scripts/check-demo-sync.py` 需 PASS。
- 唯一例外：coder 为通过 `test_every_cli_leaf_has_test_and_demo_coverage` 对既有元测试做了最小同步（新增 `("plugin", "generic-demo")` 映射并加入 `intentionally_not_in_demo`）。请独立裁定这一例外是否正当、是否削弱了元测试门禁，或应改为把 generic-demo 纳入总剧本 `steps()`。

## 必须对抗核验的点
1. **行为覆盖是否真实**（不是只摆字段/只跑静态检查）：S1 loader 注册表四函数、S2 Python + 声明式四 kind（`template`/`prompt`/`map`/`if`）同级 `compose_registry -> build_graph -> compile_graph -> invoke`、S3 allowlist 旧格式（无 `format`）经 `sync_from_disk` 加载、S4 显式 format 不一致 `VALIDATION`、S5 声明式安全门禁（重复 key `VALIDATION` / `template_file` 路径逃逸 `PATH_ESCAPE` / YAML 行数上限 `VALIDATION`）、S6 自定义 loader 共存、歧义 `VALIDATION`、多内置入口冲突 `VALIDATION`。
2. **断言是否真锁行为**：`tests/test_full_demo.py` 新增两个测试的断言是否覆盖 JSON 契约关键读数，是否有只断言 `status == "ok"` 或自证式赋值（demo 里自己算期望再断言）；失败路径能否被 demo 自身 `_expect` 捕获。
3. **pinned 哈希与热插拔真实性**：声明式模板漂移 -> `INTEGRITY`；磁盘 refresh 后演示 manager 新构图仍旧值；`reload` 后新值且旧已编译图保留；自定义 widget loader 同样走完整热插拔与旧图保留。
4. **幂等与隔离**：无 `--home` 时临时 home 清理；显式 `--home` 重跑成功；不污染真实 `<home>/.loop-graph-core`；临时文件/allowlist 是否泄漏、跨平台（Windows）路径/编码是否安全。
5. **自定义 `_WidgetPluginLoader` 合规性**：是否满足 `PluginLoader` 协议与框架调用的 `read_pinned` / `read_pinned_parsed` / `inspect` / `load` 契约；是否存在只服务 demo 的假实现（例如绕过 pinned sha256 或伪造 `LoadedPlugin`）使演示结论失真。
6. **D16 与文档一致性**：`DEMO_COVERAGE.json` 新增 area 的 modules/demo/test/test_selector/demo_files 是否准确；`docs/test-matrix.md`、`docs/plugins.md` §8 与 ADR 22 引用是否一致、无夸大。
7. **新引入风险**：是否存在只让 demo 通过的硬编码、吞异常、宽泛 `except`、临时目录未清理、或破坏既有 CLI 元测试语义的情况。

## 已知门禁（main 独立复核中，可按需自跑）
- coder 自报：`pytest -q` 1402 passed / 34 skipped；ruff、mypy（46 files）、check-compatibility、check-demo-sync PASS；旧/新 demo exit=0。
- main 已实跑 `python -m full_demo plugin generic-demo`（`PYTHONPATH=src;examples`）：status=ok，multi_entry_conflict=VALIDATION，mixed_builtin_entry=python，duplicate_key=VALIDATION，template_file_escape=PATH_ESCAPE，resource_limit=VALIDATION（DECLARATIVE_MAX_YAML_LINES）。

## 输出要求
输出 markdown 复审结论 + verdict JSON（写在回答文本里；sandbox read-only 下无需写文件，main 会落盘）：
{"verdict":"go|adjust|no-go","resolved":[...],"remaining_must_fix":[{"id","severity","file:line","issue","expected","verify","falsify"}],"new_findings":[...],"optional":[...]}
只报告真实可复现或可论证的问题；每项 must_fix 带 file:line 与 verify/falsify。
