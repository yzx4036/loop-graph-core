# 22 通用插件加载与声明式插件 ADR（#78 / #77 / #76 · 迭代 38）

> 状态：已接受（v0.10.0，迭代 38）
> 兼容基线：遵循 [ADR 20](20-compatibility-contract.md)；在 [ADR 21](21-plugin-system-adr.md) 的 v1 插件语义之上做**增量扩展**，不修改 v1 公开 API / CLI / 错误码 / allowlist 旧格式 / 热插拔与旧图代际语义。
> 对抗审查记录：`docs/.threeforge/tasks/20261229-iter38-general-plugins/`（首轮 no-go → 三轮修复 → 复审 `go`）。

## 1. 结论

| 项 | v0.10.0 决定 |
|---|---|
| 加载抽象 | 新增 `PluginLoader` 协议与 loader 注册表；`PluginManager(home, loaders=[...])` 按格式分派 |
| 内置 loader | `PythonPluginLoader`（`format="python"`）承载既有 `node_factory` 插件；`DeclarativePluginLoader`（`format="declarative"`）承载声明式插件 |
| 入口标记 | 固定文件名 `plugin.py` / `plugin.yaml` / `plugin.json`；同目录**唯一入口标记**，多入口即 `VALIDATION` |
| 自定义 loader | 无内置标记的目录 / 非标准入口文件交给已注册 loader 的 `can_load(path)` 探测；歧义 `VALIDATION` |
| 声明式插件 | YAML / JSON manifest + 可选 Markdown 模板；节点 kind 白名单 `template` / `prompt` / `map` / `if`；不执行代码、不 import、不 eval |
| allowlist | 条目可增可选 `format` 字段；旧格式 `{name: {path, sha256}}` 完全兼容；显式 `format` 必须与路径实际格式一致 |
| 安全边界 | 插件仍是**受信代码**（无沙箱）；声明式读取加资源上限、no-follow 身份校验、重复 key 拒绝；失败统一 fail closed |
| 热插拔 | 沿用 ADR 21 状态机与代际隔离；`rolled_back` 重试身份纳入 `format` |

## 2. 通用插件系统（#78）

### 2.1 协议与对象

- `PluginLoader`（`runtime_checkable` Protocol）：`format_id`、`can_load(path)`、`read_pinned(path)`、`read_pinned_parsed(path)`、`inspect(target, pinned=None)`、`load(pinned, *, expected_name=None, expected_sha=None)`。
- `LoadedPlugin`：一次动态加载的结果——`info`、`generation`、`root`、`sha256`、`version`、`node_names`、`format`。
- `default_loaders()` 返回 `[PythonPluginLoader(), DeclarativePluginLoader()]`。
- 公开入口：`detect_loader(path)`、`detect_plugin_format(path)`、`loader_for_format(format_id)`（未知格式 `VALIDATION`）。
- 新增错误码：无。沿用 ADR 21 的稳定 `error.code` 集合。

### 2.2 格式检测与唯一入口规则

- `plugin.py` → `python`；`plugin.yaml` / `plugin.json` → `declarative`。
- 目录内同时存在多个入口标记时任何探测/读取路径都 `VALIDATION`；直接传入口文件路径时该文件必须是目录内唯一标记。
- 无内置标记的已存在目录：
  - `detect_plugin_format` 保持旧公开语义返回 `python`（兼容基线）；
  - `detect_loader` 先询问**非内置**自定义 loader 的 `can_load`：唯一匹配选中，多个匹配 `VALIDATION`；
  - 无自定义匹配时：注册表含 Python 内置 loader 则回退 Python loader（后续读取按旧语义 `NOT_FOUND`），否则直接 `NOT_FOUND`。
- 非标准入口文件在交给自定义 loader 前，先执行与目录一致的唯一入口规则：父目录有内置标记时拒绝。

### 2.3 数据契约（受控访问）

- 插件只通过 loader 提供的 `LoadedPlugin` / `NodeFactory` 与 state 字典交互，不暴露框架内部可变结构。
- 扩展点：v0.10.0 内置扩展点仍只有 `node_factory`（ADR 21 §3.2 的延后项不变）；loader 注册表为下游自定义扩展点留出入口。
- 声明式 manifest 顶层字段白名单：`name`、`version`、`api_version`（精确字符串 `"1"`）、`extension_points`、`nodes`、`permissions`；未知字段 / 节点字段 / kind 一律 `VALIDATION`。

## 3. node_factory 迁移（#77）

- `node_factory` 由 `PythonPluginLoader` 承载，成为通用 loader 注册表中的一种格式实现，不再是 `PluginManager` 内的硬编码特例。
- `@plugin_node`、`Plugin`、`PluginManager` 公共签名与默认行为不变；`plugin.py` + 可选 `plugin.toml` 的布局、`PLUGIN` 校验、动态执行语义均保持 v1 原样。
- CLI 命令集（`init/inspect/validate/list/enable/disable/reload/status/test/watch`）、`--json` 单行约定、退出码 `0/1`、稳定错误码保持不变。

## 4. 声明式插件包（#76）

- 布局：`plugin.yaml` 或 `plugin.json`（恰好一个）+ 可选的同包内模板文件。
- 节点 kind 白名单：`template`（安全占位符 `{{key}}` / `{{a.b}}` 渲染）、`prompt`（生成 prompt 文本与可选 messages）、`map`（字段映射）、`if`（白名单操作符 `==` / `!=` / `in` / `exists` / `and` / `or` / `not`）。
- 模板只允许安全路径占位符，拒绝 `{% %}` / `{# #}` / 函数调用 / 属性表达式 / 算术表达式。
- 模板引用必须是插件根内普通文件（不得 `..`、绝对路径、符号链接 / 重解析点）。
- 哈希：覆盖 manifest 与全部被引用模板文件的原始字节（相对路径排序 + 长度前缀），漂移即 `INTEGRITY`，`--refresh` 重新固化。
- 与 Python 插件同级走完整生命周期：allowlist、sha256、validate/enable/disable/reload/status/test/watch、代际热插拔、旧图保留。

## 5. 安全模型

- 信任边界不变：Python 插件是受信代码；声明式插件不执行代码，但仍视为受信内容。
- 声明式资源上限（超限 `VALIDATION`，常量在 `loop_graph_core.plugins.declarative`）：

| 常量 | 上限 |
|---|---|
| `DECLARATIVE_MAX_MANIFEST_BYTES` | 256 KiB |
| `DECLARATIVE_MAX_TEMPLATE_BYTES` | 1 MiB |
| `DECLARATIVE_MAX_PACKAGE_BYTES` | 8 MiB |
| `DECLARATIVE_MAX_REFERENCED_FILES` | 64 |
| `DECLARATIVE_MAX_NODES` | 256 |
| `DECLARATIVE_MAX_NESTING_DEPTH` | 32 |
| `DECLARATIVE_MAX_YAML_LINES` | 4096（按物理行计） |

- JSON / YAML manifest 拒绝重复 key（顶层与嵌套）。
- 文件读取（manifest 与模板）：读取前 `lstat` 校验普通文件 / 非链接 / 非重解析点 / 大小；`os.open` 尽量带 `O_NOFOLLOW`；读取后以**同一 fd** 的 `(st_dev, st_ino)` 与 pre/post `lstat` 身份比对。
- `st_ino == 0`（平台无法提供稳定文件身份）直接 `INTEGRITY` fail closed，不退化用 size/mtime 等可伪造元数据。
- Windows 下额外检查 `FILE_ATTRIBUTE_REPARSE_POINT`（读取前 `PATH_ESCAPE`，读取后 `INTEGRITY`）。
- 路径规范化与链接链检查沿用 ADR 21（`PATH_ESCAPE`）。

## 6. allowlist 与回滚语义

- allowlist 条目：`{name: {path, sha256}}` 旧格式完全兼容；新增可选 `format`。
- 缺失 `format`：按路径自动检测（旧行为）。
- 显式 `format`：必须命中已注册 loader 且与路径实际格式一致；未知格式 / 不匹配 `VALIDATION`；硬错误（多入口冲突、路径逃逸等）不得被显式 format 分派掩盖。
- `rolled_back` 记录的失败身份 = `(path, sha256, format)`；仅修正 `format` 后 `sync` 会重新读取并加载，不沿用旧失败状态。
- 热插拔状态机、`SUPERSEDED` 仲裁、旧编译图代际保留、`allowlist_lock` 语义均沿用 ADR 21，未修改。

## 7. 兼容矩阵

| 既有面 | v0.10.0 行为 |
|---|---|
| `Plugin` / `@plugin_node` / `PluginManager` 公开 API | 签名与默认行为不变（`check-compatibility.py` v0.7.0 / v0.8.0 基线门禁通过） |
| CLI 命令 / 参数 / `--json` / 退出码 | 不变；新增格式只体现为 `format` 字段与 `detect_plugin_format` 扩充 |
| 稳定错误码 9 种 | 不增不改；新校验全部映射到既有 `VALIDATION` / `INTEGRITY` / `PATH_ESCAPE` / `NOT_FOUND` |
| allowlist 旧格式（无 `format`） | 完全兼容，按路径自动检测 |
| Python `node_factory` 插件 | 无需修改，走 `PythonPluginLoader` |
| 热插拔 / 旧图 / `SUPERSEDED` | 语义不变 |
| `detect_plugin_format` 无内置标记目录 | 保持返回 `"python"`；`PythonPluginLoader.can_load` 仍为 `True` |

## 8. 验收证据

- `tests/test_plugins_core.py`、`tests/test_plugins_cli.py`、`tests/test_plugins_declarative.py`：175 passed；全量 `python -m pytest -q`：1400 passed / 34 skipped。
- `ruff`、`mypy src`（46 files）、`scripts/check-compatibility.py`（v0.7.0 + v0.8.0）、`scripts/check-demo-sync.py` 全通过。
- `examples/full_demo` 与 `DEMO_COVERAGE.json` 已同步（D16）。
- 对抗审查三轮闭环：F-01..F-05、N-01..N-03、O-01..O-02 全部解决，最终结论 `go`。
