# 架构：plugin generic-demo（#79 / 迭代 39）

> 角色：写案（architect）落盘方案，coder 必须照此实施；与 requirements.md 冲突时以 requirements.md 的验收口径为准，本文件负责把实现契约细化到可落码。
> 基线：v0.10.0（ADR 22，`docs/design/22-plugin-loader-declarative-adr.md`）。

## 1. 兼容红线与文件白名单

### 1.1 兼容红线（ADR 20 / ADR 22）

1. `python -m full_demo plugin demo` 的**实现、输出 JSON 契约、现有测试断言完全不变**：不得改 `_cmd_demo`、`_PLUGIN_TEMPLATE`、`_write_plugin`、`_demo_dag`、`_invoke_with_registry` 与 `demo` 子命令注册行的行为。
2. 既有 `tests/test_full_demo.py:1124-1157` 两个用例的断言不得修改。
3. `src/` 零改动（含 `plugins` 包、错误码、公开 API）。
4. 既有 `DEMO_COVERAGE.json` 的所有 area（尤其 `plugins` / `plugins-task-orchestration` / `plugins-cli`）的 `demo` 字符串与字段不得改动，只允许**新增** `plugins-general` area。
5. 不新增依赖；运行期不联网；不写真实用户 home 的 allowlist（全部场景 home 都在临时 home 或 `--home` 子目录内）。

### 1.2 文件白名单（coder 只可动这些）

| 文件 | 改动性质 |
|---|---|
| `examples/full_demo/commands/plugin.py` | 新增 `generic-demo` 子命令与私有辅助；旧代码不动 |
| `examples/full_demo/DEMO_COVERAGE.json` | 新增 `plugins-general` area（插入位置与条目见 §7，JSON 缩进 2 空格与现文件一致） |
| `tests/test_full_demo.py` | 新增两个总剧本测试（追加在旧 plugin demo 测试之后，不改旧用例） |
| `docs/test-matrix.md` | 更新插件行（可顺带 full_demo 行） |
| `docs/plugins.md` | §8 增加 `generic-demo` 说明 |
| `docs/.threeforge/tasks/20261229-iter39-issue79-acceptance-demo/coding-result.md` | 自述交付（改动摘要 + 门禁读数） |

越界（含 `src/`、`scripts/`、其他 docs、`TODO.md`）一律回退，不在本任务范围。

## 2. 改动点与命令结构

### 2.1 `register()` 注册（D16 静态门禁硬约束）

在 `examples/full_demo/commands/plugin.py:185-190` 的 `register()` 内**追加**：

```python
    generic = sub.add_parser(
        "generic-demo",
        help="通用插件系统验收：loader 注册表 + 声明式 + allowlist + 安全门禁 + 自定义 loader（临时 home 自包含）",
    )
    generic.set_defaults(func=_cmd_generic_demo)
```

约束（来自 `scripts/check-demo-sync.py:155-158,204-213`）：
- `add_parser` 的首参必须是**字面量字符串** `"generic-demo"`；
- `register()` 体内**禁止 `if` 条件分支**（`_ArgparseInterp` 遇 `ast.If` 直接 `ambiguous` 失败关闭）；
- 不要为了「省行数」把注册挪进 helper 循环；保持与现有 `demo` 同一写法，仅多两行。
- `generic` 复用现有的 `sub`（`plugin` 组的 subparsers），不要新建组。

### 2.2 命令入口行为

```python
def _cmd_generic_demo(args: argparse.Namespace) -> int:
```

- home 解析：`args.home`（全局 `--home`，`examples/full_demo/common.py:34`）非 `None` 用之；否则 `tempfile.TemporaryDirectory(prefix="full-demo-plugin-generic-")`，`finally` 里 `cleanup()`（照抄旧 `_cmd_demo:82-88,180-182` 的写法）。
- 所有内部断言失败一律 `raise RuntimeError(f"...读数异常...")`，让 CLI 以退出码 1 暴露（与旧 demo 一致，不吞异常）。
- 成功时 `emit_json({...})` 单个 JSON 对象并 `return 0`；**不**输出额外 print/日志到 stdout。
- 单文件内实现，不新建模块文件（白名单只有 `plugin.py`）。

### 2.3 私有辅助（建议拆分，函数名可微调，职责不可缺）

| 辅助 | 职责 |
|---|---|
| `_write_python_plugin(directory, *, version="0.1.0")` | 写 `plugin.py`（§5.2 模板：`@plugin_node("generic_py_echo")`，输出 `"py:" + state.get("text","")`；`Plugin(name="generic-py", version=..., api_version="1")`）。不复用旧 `_PLUGIN_TEMPLATE`（避免牵连旧 demo）。 |
| `_write_declarative_plugin(directory, *, greet_suffix="")` | 写 `plugin.yaml`（§5.2）+ `templates/greet.md`（`hello {{text}}` / `hello {{text}} v2`；`greet_suffix` 为 `""` 或 `" v2"`，模板内容 `f"hello {{{{text}}}}{greet_suffix}"`）。 |
| `_write_widget_plugin(directory, *, version, suffix)` | 写 `plugin.widget`（JSON，§6）。 |
| `_read_allowlist_file(home)` / `_write_allowlist_file(home, entries)` / `_reset_scenario_home(scenario_home)` | 读写 / 重置 `<scenario_home>/.loop-graph-core/plugins.json`（结构 §3.1；重置为 `{"version": 1, "enabled": {}}`）。 |
| `_invoke(manager, dag, state)` | `compose_registry() → build_graph(dag, snapshot) → compile_graph(..., max_steps=10, engine="minigraph")`，返回 `compiled`；调用方 `compiled.invoke(state)`。 |
| `_capture_error(fn)` | 执行并捕获 `PluginError`，返回 `{"error_type": type(exc).__name__, "code": exc.code}`；未抛则 `RuntimeError` 失败。 |
| `class _WidgetPluginLoader` | 最小自定义 `PluginLoader`（§6）。 |

`from loop_graph_core.plugins.declarative import DECLARATIVE_MAX_YAML_LINES`、`from loop_graph_core.plugins.manifest import compute_plugin_sha256` 可按需引入（两模块均在 D16 公开模块清单内）；其余公开 API 只从 `loop_graph_core.plugins` 顶层导入。

## 3. 场景 home 布局与幂等

### 3.1 布局

- 顶层 `home` = `args.home` 或 `TemporaryDirectory(prefix="full-demo-plugin-generic-")`（`--home` 缺省时清理）。
- 每个场景在 `home / "generic-demo" / <scenario>` 下用自己的 `PluginManager(scenario_home)`，**互不共享 allowlist**：

| scenario | 用途 | 路径常量（建议） |
|---|---|---|
| `loaders` | 格式检测与 loader 选择（无 manager） | `py-dir/`、`decl-dir/`、`unmarked-dir/`、`widget-dir/`、`mixed-dir/`（`plugin.py`+`plugin.yaml`） |
| `main` | Python + 声明式同级构图（b）、声明式 pinned 漂移/refresh/reload（d） | `py-plugin/`、`decl-plugin/`（含 `plugin.yaml` + `templates/greet.md`） |
| `legacy` | allowlist 旧格式（无 `format`）经 `sync_from_disk` 加载 | `py-plugin/` |
| `format-mismatch` | 显式 `format` 与实际不一致 | `py-plugin/` |
| `security` | 重复 key / `template_file` 逃逸 / 资源上限 | `dup-key/`、`template-escape/`、`resource-limit/` |
| `custom` | 自定义 `WidgetLoader` + 与内置 loader 共存 + reload + 歧义 | `widget-dir/`、`py-plugin/`、`ambiguous-dir/`、`mixed-builtin-dir/` |

- 真源路径约定（写死即可，不调私有 API）：allowlist 文件 = `<scenario_home>/.loop-graph-core/plugins.json`（`manager.py:73,366-374`），结构 `{"version": 1, "enabled": {<name>: {"path", "sha256"[, "format"]}}}`（`manager.py:437-459`）。场景内 allowlist 读写 / 重置统一走 `_read_allowlist_file` / `_write_allowlist_file` / `_reset_scenario_home`。

### 3.2 幂等（显式 `--home` 重复执行必须成功）

- 每个用 manager 的场景在**开始前**调用 `_reset_scenario_home(scenario_home)`：mkpath 后把该场景 allowlist 写为 `{"version": 1, "enabled": {}}`（覆盖上一轮残留；否则上一轮 declarative v2 的 pinned 哈希会让本轮第一次 `enable` 直接 `INTEGRITY`）。
- 场景内插件文件每次运行都**整文件重写**（`write_text(..., encoding="utf-8")`），不在旧内容上追加。
- 场景之间只共享 `home` 根，不共享 manager / allowlist；顶层 `home/.loop-graph-core` 不创建（不污染真实 allowlist 语义）。
- 不需要在结尾 `disable` 清 allowlist（下一轮 `_reset_scenario_home` 已清）；若 coder 顺手 disable 也可，但不得改变契约输出中的任何读数。

## 4. 输出 JSON 摘要契约

`emit_json` 的**顶层键与取值**如下（这是测试断言的唯一口径；`error_type` 必须是异常的 `type(exc).__name__`，`code` 必须是 `exc.code`，不得手写字面量冒充）：

```json
{
  "status": "ok",
  "home": "<str(home)>",
  "loaders": {
    "default_format_ids": ["python", "declarative"],
    "detect_plugin_format": {
      "python_dir": "python",
      "declarative_dir": "declarative",
      "unmarked_dir": "python"
    },
    "loader_for_format": {"python": "python", "declarative": "declarative"},
    "unknown_format": {"error_type": "PluginValidationError", "code": "VALIDATION"},
    "detect_loader": {
      "python_dir": "python",
      "declarative_dir": "declarative",
      "widget_dir": "widget"
    },
    "multi_entry_conflict": {"error_type": "PluginValidationError", "code": "VALIDATION"}
  },
  "python_plugin": {
    "name": "generic-py",
    "format": "python",
    "node_type": "generic_py_echo",
    "state": "enabled",
    "output": "py:hi"
  },
  "declarative_plugin": {
    "name": "generic-decl",
    "format": "declarative",
    "entry": "plugin.yaml",
    "kinds": ["template", "prompt", "map", "if"],
    "node_types": ["decl_greeting", "decl_map", "decl_prompt", "decl_verdict"],
    "outputs": {
      "greeting": "hello hi",
      "prompt": "prompt:hello hi",
      "messages": [{"role": "user", "content": "prompt:hello hi"}],
      "echo_text": "hello hi",
      "verdict": "yes"
    }
  },
  "allowlist": {
    "legacy_no_format": {
      "allowlist_entry_had_format": false,
      "applied": ["generic-py"],
      "skipped": [],
      "failures": [],
      "output": "py:hi"
    },
    "explicit_format_mismatch": {"error_type": "PluginValidationError", "code": "VALIDATION"}
  },
  "declarative_hot_swap": {
    "integrity_gate": {"error_type": "PluginIntegrityError", "code": "INTEGRITY"},
    "after_refresh_before_reload_output": "hello hi",
    "after_reload_output": "hello hi v2",
    "old_graph_preserved": {"after_reload": "hello hi"}
  },
  "declarative_security": {
    "duplicate_key": {"error_type": "PluginValidationError", "code": "VALIDATION"},
    "template_file_escape": {"error_type": "PluginPathError", "code": "PATH_ESCAPE"},
    "resource_limit": {
      "error_type": "PluginValidationError",
      "code": "VALIDATION",
      "limit": "DECLARATIVE_MAX_YAML_LINES"
    }
  },
  "custom_loader": {
    "format_id": "widget",
    "detect_loader_selected": "widget",
    "inspect": {
      "name": "generic-widget",
      "format": "widget",
      "node_names": ["generic_widget_echo"],
      "dynamic_validated": true
    },
    "enable_state": "enabled",
    "output": "widget:hi",
    "integrity_gate": {"error_type": "PluginIntegrityError", "code": "INTEGRITY"},
    "after_refresh_before_reload_output": "widget:hi",
    "after_reload_output": "widget:hi v2",
    "old_graph_preserved": {"after_reload": "widget:hi"},
    "coexists_builtin_python": {"inspect_format": "python", "output": "py:hi"},
    "ambiguity": {"error_type": "PluginValidationError", "code": "VALIDATION"},
    "mixed_builtin_entry": "python"
  }
}
```

字段来源约束：

| 字段 | 取值方式 |
|---|---|
| `loaders.default_format_ids` | `[loader.format_id for loader in default_loaders()]` |
| `loaders.detect_plugin_format.*` | 直接调 `detect_plugin_format(<dir>)` 的真实返回值 |
| `loaders.loader_for_format` | `loader_for_format("python").format_id` / `("declarative").format_id` |
| `loaders.unknown_format` | `loader_for_format("bogus")` 抛出的异常 `type/code` |
| `loaders.detect_loader.*` | `detect_loader(dir).format_id`；`widget_dir` 传 `loaders=[*default_loaders(), _WidgetPluginLoader()]` |
| `loaders.multi_entry_conflict` | `detect_loader(mixed_dir)` 与 `detect_loader(mixed_dir, loaders=[*default_loaders(), _WidgetPluginLoader()])` **两种都**抛 `PluginValidationError`（证明自定义 loader 不能掩盖硬错误，`loader.py:470-472`），取其 `type/code` |
| `python_plugin.format` | `manager.inspect_path(py_dir).format`（顺带演练 inspect） |
| `python_plugin.state` | `manager.enable("generic-py", py_dir).state` |
| `declarative_plugin.entry` | `manager.inspect_path(decl_dir).entry`（应为 `"plugin.yaml"`） |
| `declarative_plugin.node_types` | `list(manager.inspect_path(decl_dir).node_names)`（已排序：`decl_greeting, decl_map, decl_prompt, decl_verdict`） |
| `declarative_plugin.kinds` | 固定 `["template", "prompt", "map", "if"]`（manifest 声明的四种 kind，断言每种都在 DAG 里产出了对应输出） |
| `declarative_plugin.outputs` | v1 声明式 DAG `invoke({"text": "hi"})` 返回 state 中 5 个键的投影；`messages` 直接取 state 值 |
| `allowlist.legacy_no_format.*` | 见 §5.3；`applied/skipped` 为 `list(result.applied)/list(result.skipped)`，`failures` 为 `[f.code for f in result.failures]`（应 `[]`）；`allowlist_entry_had_format` 为改写前磁盘条目是否含 `format` 键（应为 `false`，直接用 `"format" in entry` 算出） |
| `declarative_hot_swap.old_graph_preserved.after_reload` | drift 前编译的 `old_graph.invoke({"text": "hi"})["greeting"]`（reload 之后再调一次） |
| `custom_loader.mixed_builtin_entry` | `detect_loader(mixed_builtin_dir, loaders=[*default_loaders(), _WidgetPluginLoader()]).format_id`（内置标记优先，应为 `"python"`，`loader.py:466-469`） |
| `custom_loader.coexists_builtin_python` | 同一个 custom manager 里 `inspect_path(py_dir).format` 与 Python DAG `invoke({"text": "hi"})["generic_py_echo"]` |

未列出的键不得出现（测试按精确 dict 断言若干子对象时会被多余键打断）；全部错误字典统一为 `{"error_type", "code"}`（`resource_limit` 额外带 `"limit"`）。

## 5. 场景详细设计

通用件：
- `_invoke(manager, dag, state)` = `snapshot = manager.compose_registry(); graph = build_graph(dag, snapshot); compiled = compile_graph(graph, max_steps=10, engine="minigraph"); return compiled`。旧图保留断言用**同一个 `compiled` 对象**在 reload 之后再次 `.invoke(...)`（与旧 demo `old_graph` 同法，`plugin.py:96-99,125-130`）。
- 只有插件节点的最小 DAG：`DagSpec.from_dict({"schema_version": 1, "entry": "n1", "nodes": [{"id": "n1", "type": <node_type>}]})`。
- 所有错误捕获统一走 `_capture_error`：只捕获 `PluginError` 子类，返回 `{"error_type": type(exc).__name__, "code": exc.code}`；未抛异常即 `raise RuntimeError(...)`（fail closed，不许「没报错也算过」）。

### 5.1 S1 `loaders`：格式检测与 loader 选择（验收 a + c 的多入口冲突）

1. 写目录：`py-dir`（`plugin.py`，见 §5.2 模板）、`decl-dir`（完整 `plugin.yaml` + `templates/greet.md`，见 §5.2）、`unmarked-dir`（放一个无关文件如 `README.txt`，**无**任何入口标记）、`widget-dir`（`plugin.widget`，见 §6）、`mixed-dir`（同时放 `plugin.py` 与 `plugin.yaml`）。
2. 断言并记录：
   - `[l.format_id for l in default_loaders()] == ["python", "declarative"]`；
   - `detect_plugin_format(py_dir) == "python"`；`detect_plugin_format(decl_dir) == "declarative"`；`detect_plugin_format(unmarked_dir) == "python"`（无标记目录的旧兼容语义，`loader.py:251-252`）；
   - `loader_for_format("python").format_id == "python"`、`loader_for_format("declarative").format_id == "declarative"`；`loader_for_format("bogus")` → `_capture_error` 得 `VALIDATION`；
   - `detect_loader(py_dir).format_id == "python"`、`detect_loader(decl_dir).format_id == "declarative"`、`detect_loader(widget_dir, loaders=[*default_loaders(), _WidgetPluginLoader()]).format_id == "widget"`；
   - `multi_entry_conflict`：`detect_loader(mixed_dir)` 与 `detect_loader(mixed_dir, loaders=[*default_loaders(), _WidgetPluginLoader()])` **都**必须抛 `PluginValidationError`（唯一入口标记冲突 `VALIDATION`，`manifest.py:440-447`；且不被自定义 loader 掩盖，`loader.py:470-472`）。两次都捕获成功才写入字段。

### 5.2 S2 `main`：同级构图（b）+ 声明式热插拔（d）

**Python 插件**（写 `main/py-plugin/plugin.py`，常量 `_GENERIC_PY_TEMPLATE`，不复用旧 `_PLUGIN_TEMPLATE`）：

```python
from loop_graph_core.plugins import Plugin, plugin_node


@plugin_node("generic_py_echo")
def build_generic_py_echo(node):
    def run(state):
        return {"generic_py_echo": "py:" + state.get("text", "")}

    return run


PLUGIN = Plugin(name="generic-py", version="0.1.0", api_version="1")
```

**声明式插件**（写 `main/decl-plugin/plugin.yaml` 与 `main/decl-plugin/templates/greet.md`）：

`templates/greet.md`（v1）：`hello {{text}}`（末尾换行可有可无；v2 改为 `hello {{text}} v2`）。

`plugin.yaml`（v1；v2 时**只改模板文件**，manifest 不动）：

```yaml
name: generic-decl
version: 0.1.0
api_version: "1"
extension_points: [node_factory]
nodes:
  - name: decl_greeting
    kind: template
    template_file: templates/greet.md
    output: greeting
  - name: decl_prompt
    kind: prompt
    template: "prompt:{{greeting}}"
    output: prompt
    role: user
    messages_output: messages
  - name: decl_map
    kind: map
    mapping:
      echo_text: greeting
  - name: decl_verdict
    kind: if
    condition:
      op: "=="
      path: text
      value: hi
    output: verdict
    then: "yes"
    else: "no"
```

- 该 manifest 用安全 YAML 子集可解析（`"1"` / `"=="` 加引号、`0.1.0` 非浮点、行内列表 `[node_factory]` 支持；见 `declarative.py:96-487`）；覆盖 `template` / `prompt` / `map` / `if` 四 kind（`declarative.py:51`）。
- DAG（`_DECL_DAG`）：`entry: "n1"`，节点 `n1=decl_greeting` / `n2=decl_prompt` / `n3=decl_map` / `n4=decl_verdict`，`edges: [["n1","n2"],["n2","n3"],["n3","n4"]]`。
- 输入 `{"text": "hi"}` 的期望读数：`greeting="hello hi"`、`prompt="prompt:hello hi"`、`messages=[{"role":"user","content":"prompt:hello hi"}]`、`echo_text="hello hi"`、`verdict="yes"`。

**步骤**（`main_home` 先 `_reset_scenario_home`）：

1. `manager = PluginManager(main_home)`。
2. `py_status = manager.enable("generic-py", main_home/"py-plugin")`，`py_info = manager.inspect_path(main_home/"py-plugin")`；`py_info.format == "python"`，`py_status.state == "enabled"`；Python DAG invoke → `"py:hi"`。
3. `decl_status = manager.enable("generic-decl", main_home/"decl-plugin")`，`decl_info = manager.inspect_path(main_home/"decl-plugin")`；`decl_info.format == "declarative"`、`decl_info.entry == "plugin.yaml"`、`node_types` 取 `list(decl_info.node_names)`。
4. `old_decl_graph = _invoke(manager, _DECL_DAG, {"text": "hi"})` → 校验 5 键等于期望读数，写入 `declarative_plugin.outputs`。
5. **漂移**：改写 `templates/greet.md` 为 v2（只改模板）；`manager.reload("generic-decl")` 必须抛 `PluginIntegrityError` → `declarative_hot_swap.integrity_gate`。
6. **磁盘 refresh**（不切活动代际）：`disk = PluginManager(main_home); disk.enable("generic-decl", main_home/"decl-plugin", refresh=True)`（与旧 demo `plugin.py:113-116` 同法）。
7. `before = _invoke(manager, _DECL_DAG, {"text": "hi"})` → `greeting` 仍为 `"hello hi"` → `after_refresh_before_reload_output`。
8. `reload_status = manager.reload("generic-decl")`；`reload_status.state == "enabled"`。
9. `after = _invoke(manager, _DECL_DAG, {"text": "hi"})` → `greeting == "hello hi v2"`（同时 `prompt/echo_text` 也应带 v2，实现可断言但不入契约字段）→ `after_reload_output`。
10. `old_decl_graph.invoke({"text": "hi"})["greeting"] == "hello hi"` → `old_graph_preserved.after_reload`。

> 说明：v2 只改模板 → 哈希覆盖 manifest + 引用模板（`declarative.py:1409-1483`）所以 `reload` 在哈希门禁处 `INTEGRITY`；`enable(refresh=True)` 重算 pinned；`manager.reload` 才切换活动代际。

### 5.3 S3 `legacy`：allowlist 旧格式（无 `format`）经 `sync_from_disk` 加载（验收 c）

1. `_reset_scenario_home`；写 `legacy/py-plugin/plugin.py`（§5.2 模板）。
2. `m1 = PluginManager(legacy_home)`；`m1.enable("generic-py", legacy_home/"py-plugin")`（此时 allowlist 条目带 `format: "python"`，`manager.py:606-609`）。
3. 读 `<legacy_home>/.loop-graph-core/plugins.json`：断言 `enabled["generic-py"]["format"] == "python"`；`del` 该键（模拟 v0.10.0 之前旧格式）；`json.dumps(..., ensure_ascii=False)` 写回，**整文件覆盖**。
4. `m2 = PluginManager(legacy_home)`；`result = m2.sync_from_disk()`；断言 `tuple(result.applied) == ("generic-py",)`、`result.failures == ()`（`format=None` 走路径自动检测，`manager.py:222-223`）。
5. `_invoke(m2, single_node("generic_py_echo"), {"text": "hi"})` → `"py:hi"`。
6. 输出 `allowlist.legacy_no_format`：`allowlist_entry_had_format`（改写前是否含 `format`，应为 `false`）、`applied` / `skipped` / `failures`（`[f.code for f in result.failures]`）、`output`。

### 5.4 S4 `format-mismatch`：显式 `format` 与实际不一致（验收 c）

1. `_reset_scenario_home`；写 `format-mismatch/py-plugin/plugin.py`。
2. `m1 = PluginManager(fh)`；`m1.enable("generic-py", py_dir)`。
3. 读 allowlist，把 `enabled["generic-py"]["format"]` 改为 `"declarative"`，整文件写回。
4. `m2 = PluginManager(fh)`；`_capture_error(lambda: m2.enable("generic-py", py_dir))` → 必须得 `{"error_type": "PluginValidationError", "code": "VALIDATION"}`（`manager.py:554-563`：显式 format 与读取到的实际格式 `python` 不一致）→ `allowlist.explicit_format_mismatch`。

### 5.5 S5 `security`：声明式安全门禁（验收 e）

`m = PluginManager(security_home)`（先 `_reset_scenario_home`）；三个用例目录，均只调用 `m.inspect_path(<case_dir>)`（走 loader 的 `read_pinned` + `inspect`，天然覆盖 `read_pinned_declarative`）：

1. `dup-key/plugin.yaml`：顶层重复 key（如两行 `name:`），其余字段合法。期望 `VALIDATION`（`declarative.py:187-188`）。
2. `template-escape/plugin.yaml`：合法 manifest，但节点 `kind: template` 的 `template_file: "../escape.md"`（`output: text`）。期望 `{"error_type": "PluginPathError", "code": "PATH_ESCAPE"}`（`_validate_relative_entry`，`manifest.py:450-465`；`declarative.py:612`）。
3. `resource-limit/plugin.yaml`：合法 manifest 后追加 `"# pad\n" * (DECLARATIVE_MAX_YAML_LINES + 1)` 行注释（物理行数 `> DECLARATIVE_MAX_YAML_LINES`）。期望 `VALIDATION`（`declarative.py:110-115`）；输出额外带 `"limit": "DECLARATIVE_MAX_YAML_LINES"`。
   - 备选（二选一，结果须同形）：构造 `nodes` 数量 `> DECLARATIVE_MAX_NODES` 的 manifest（`declarative.py:710-716`），此时 `"limit": "DECLARATIVE_MAX_NODES"`；契约默认按 YAML 行数，若 coder 选 nodes 路线必须同步改测试断言（不建议）。

### 5.6 S6 `custom`：自定义 loader 与内置 loader 共存（验收 f）

1. `_reset_scenario_home(custom_home)`；写：`widget-dir/plugin.widget`（§6，v1）、`py-plugin/plugin.py`、`ambiguous-dir/plugin.widget`、`mixed-builtin-dir/`（`plugin.py` + `plugin.widget`）。
2. `widget_loader = _WidgetPluginLoader()`；`loaders = [*default_loaders(), widget_loader]`；`manager = PluginManager(custom_home, loaders=loaders)`。
3. `detect_loader(widget_dir, loaders=loaders).format_id == "widget"` → `detect_loader_selected`。
4. `info = manager.inspect_path(widget_dir)` → `{"name": "generic-widget", "format": "widget", "node_names": ["generic_widget_echo"], "dynamic_validated": True}`。
5. `st = manager.enable("generic-widget", widget_dir)` → `enable_state == "enabled"`；`old_widget_graph = _invoke(manager, single_node("generic_widget_echo"), {"text": "hi"})` → `"widget:hi"`。
6. **与内置 loader 共存**：`manager.inspect_path(py_dir).format == "python"`；`manager.enable("generic-py", py_dir)`；Python DAG invoke → `"py:hi"` → `coexists_builtin_python`。
7. **reload 流程**（与声明式同法）：改写 `plugin.widget` 为 v2（version `0.2.0`、`suffix` `" v2"`，见 §6）→ `manager.reload("generic-widget")` 抛 `PluginIntegrityError` → `integrity_gate`；`disk = PluginManager(custom_home, loaders=loaders); disk.enable("generic-widget", widget_dir, refresh=True)`；manager 新构图仍 `"widget:hi"` → `after_refresh_before_reload_output`；`manager.reload("generic-widget")` 后新构图 `"widget:hi v2"` → `after_reload_output`；`old_widget_graph` 仍 `"widget:hi"` → `old_graph_preserved.after_reload`。
8. **歧义 fail closed**：`detect_loader(ambiguous_dir, loaders=[*default_loaders(), _WidgetPluginLoader(), _WidgetPluginLoader("widget-alt")])` → `_capture_error` 必须得 `{"error_type": "PluginValidationError", "code": "VALIDATION"}`（`loader.py:488-493`）→ `ambiguity`。
9. **混合内置入口目录**：`detect_loader(mixed_builtin_dir, loaders=loaders).format_id == "python"`（内置标记优先，`loader.py:466-469`）→ `mixed_builtin_entry`。
10. 清理：不强制（下一轮 `_reset_scenario_home` 已清；场景 home 独立）。

### 5.7 顶层 `home` 与输出

- `_cmd_generic_demo` 最后 `emit_json({...})`（§4 结构），`"home": str(home)`；`return 0`。
- 所有场景按 S1 → S2 → S3 → S4 → S5 → S6 顺序执行，任一断言失败 `RuntimeError` 冒泡到 CLI（退出码 1，不输出 `status: ok`）。

## 6. 自定义 WidgetLoader 规格

目的：证明 `PluginLoader` 注册表对**非内置格式**开放，且自定义 loader 与内置 loader 在同注册表内共存（ADR 22 §1 表「自定义 loader」行、§2.2）。

### 6.1 标记与数据

- 标记文件：`plugin.widget`（**非** `plugin.py` / `plugin.yaml` / `plugin.json`，因此宿主目录是「无内置标记目录」，`detect_loader` 会交给非内置自定义 loader 探测，`loader.py:473-493`）。
- 内容为单个 JSON 对象：

```json
{"name": "generic-widget", "version": "0.1.0", "node_type": "generic_widget_echo", "prefix": "widget", "suffix": ""}
```

v2（drift 用）：`version` → `"0.2.0"`、`suffix` → `" v2"`，其余不变。节点输出：`f"{prefix}:{state.get('text', '')}{suffix}"` → v1 `"widget:hi"`，v2 `"widget:hi v2"`。

### 6.2 类规格（放在 `plugin.py`，私有类 `_WidgetPluginLoader`）

- `__init__(self, format_id: str = "widget") -> None`：`self.format_id = format_id`（歧义用例用 `_WidgetPluginLoader("widget-alt")` 拿第二个 `format_id` 不同的实例）。
- `can_load(self, path) -> bool`：`Path(path).is_dir() and (Path(path) / "plugin.widget").is_file()`；任何 `OSError/TypeError/ValueError` 返回 `False`（不得抛）。
- `read_pinned(self, path) -> PinnedPlugin`：
  - 接受目录或该目录的 `plugin.widget` 文件路径；`root = 目标目录 resolve()`；缺失标记文件 → `PluginNotFoundError`；
  - `data = (root / "plugin.widget").read_bytes()`；`sha = compute_plugin_sha256({"plugin.widget": data})`（`from loop_graph_core.plugins.manifest import compute_plugin_sha256`，与 ADR 21 §5.3 哈希口径一致）；
  - 返回 `PinnedPlugin(root=root, entry_bytes=data, manifest_bytes=None, sha256=sha, format=self.format_id, files={"plugin.widget": data}, entry_file="plugin.widget")`（字段定义见 `manifest.py:357-376`）。
- `read_pinned_parsed(self, path)`：直接返回 `self.read_pinned(path)`（协议要求，`loader.py:95`）。
- `inspect(self, target, pinned=None) -> PluginInfo`：
  - `raw` 为 `target`（已是 `PinnedPlugin`）或 `pinned` 或 `self.read_pinned(target)`；`raw.format != self.format_id` → `PluginValidationError`；
  - 解析 `raw.entry_bytes` UTF-8 → JSON 对象（失败 → `PluginValidationError`），校验 `name/version/node_type/prefix` 为非空 `str`、`suffix` 为 `str`（缺省 `""`）；
  - 返回 `PluginInfo(name=..., version=..., api_version="1", entry="plugin.widget", extension_points=("node_factory",), node_names=(node_type,), permissions=(), dynamic_validated=True, format=self.format_id)`（`PluginInfo` 字段见 `manifest.py:258-270`）。
- `load(self, pinned, *, expected_name=None, expected_sha=None) -> LoadedPlugin`：
  - `pinned.format != self.format_id` → `PluginValidationError`；
  - `check_expected_sha256(pinned.sha256, expected_sha)`（`from loop_graph_core.plugins.manifest import check_expected_sha256`，不等即 `PluginIntegrityError` → `INTEGRITY`）；
  - 解析/校验同上；`expected_name is not None and name != expected_name` → `PluginValidationError`（`enable`/`reload` 会传 `expected_name`，`manager.py:572-574,735-737`）；
  - 工厂：`{node_type: factory}`，`factory(dag_node)` 返回 `run(state) -> {node_type: f"{prefix}:{state.get('text', '')}{suffix}"}`；
  - `module = ModuleType(f"loop_graph_widget_{name}")`，`module.__file__ = str(pinned.root / "plugin.widget")`，`module.__package__ = ""`；
  - `generation = PluginGeneration(version=version, sha256=pinned.sha256, module=module, factories=MappingProxyType({node_type: factory}), loaded_at=<UTC ISO 字符串，可用 datetime.now(timezone.utc).isoformat()>)`；
  - 返回 `LoadedPlugin(info=..., generation=generation, root=pinned.root, sha256=pinned.sha256, version=version, node_names=(node_type,), format=self.format_id)`（字段见 `loader.py:72-83`）。

### 6.3 与框架的契约要点（不要多做）

- 必须能通过 `isinstance(loader, PluginLoader)`（`runtime_checkable` Protocol：属性 `format_id` + 五个方法齐全）。
- 管理器侧会做：`_loaders_by_format[loader.format_id]` 唯一登记（`manager.py:197-201`）；`_read_pinned_for_entry` 对显式 `format` 条目要求 `raw.format == entry.format`（`manager.py:247-252`）；`_load_from_raw` 按 `raw.format` 取回同一个 loader（`manager.py:531`）。
- 自定义 loader 的「未知字段/更大校验」不做额外扩展：demo 只演示最小闭环，不实现沙箱、不做权限、不读其他文件。

## 7. DEMO_COVERAGE.json 增量

在 `examples/full_demo/DEMO_COVERAGE.json` 的 `areas` 数组中**紧跟 `plugins-cli` 条目（现 `186-197` 行）之后**插入（顺序不影响门禁，仅为归组可读；2 空格缩进、中文标点与现文件一致）：

```json
    {
      "area": "plugins-general",
      "modules": [
        "src/loop_graph_core/plugins/__init__.py",
        "src/loop_graph_core/plugins/declarative.py",
        "src/loop_graph_core/plugins/errors.py",
        "src/loop_graph_core/plugins/loader.py",
        "src/loop_graph_core/plugins/manager.py",
        "src/loop_graph_core/plugins/manifest.py"
      ],
      "demo": "python -m full_demo plugin generic-demo",
      "test": "tests/test_full_demo.py",
      "test_selector": "tests/test_full_demo.py::test_plugin_generic_demo_end_to_end",
      "demo_files": [
        "examples/full_demo/commands/plugin.py"
      ]
    }
```

约束（对应 `scripts/check-demo-sync.py:627-718`）：
- `modules` 是精确文件路径（不得目录前缀），与 `plugins` area 相同的 6 个公开模块（重复登记是允许的：`compare_modules` 做集合比较）。
- `demo` 命令必须能被 `check_demo_target` 静态解析：`plugin generic-demo` 路径来自 §2.1 的字面量 `add_parser`。
- `test_selector` 指向的 `test_plugin_generic_demo_end_to_end` 必须真实存在于 `tests/test_full_demo.py` 模块级 `def`（非 fixture）。
- `demo_files` 只登记本次实际改动的 demo 文件 `examples/full_demo/commands/plugin.py`。
- **不得**修改既有任何 area 的 `demo` / `test` / `test_selector` / `modules` 字符串。

## 8. tests/test_full_demo.py 新增测试规格

追加在 `test_plugin_demo_explicit_home_is_reusable`（现 `1150-1157` 行）之后；不改该文件既有 import（`json` / `Path` / `run_demo` 已具备）。测试函数名必须与 §7 的 `test_selector` 一致。

### 8.1 `test_plugin_generic_demo_end_to_end(tmp_path)`

```python
def test_plugin_generic_demo_end_to_end(tmp_path):
    """plugin generic-demo：loader 注册表 / 双格式同级构图 / allowlist / 安全门禁 / 自定义 loader 读数。"""
    proc = run_demo(tmp_path / "home", "plugin", "generic-demo")
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "ok"
    assert Path(payload["home"]).is_dir()

    loaders = payload["loaders"]
    assert loaders["default_format_ids"] == ["python", "declarative"]
    assert loaders["detect_plugin_format"] == {
        "python_dir": "python",
        "declarative_dir": "declarative",
        "unmarked_dir": "python",
    }
    assert loaders["loader_for_format"] == {"python": "python", "declarative": "declarative"}
    assert loaders["unknown_format"] == {"error_type": "PluginValidationError", "code": "VALIDATION"}
    assert loaders["detect_loader"] == {
        "python_dir": "python",
        "declarative_dir": "declarative",
        "widget_dir": "widget",
    }
    assert loaders["multi_entry_conflict"] == {"error_type": "PluginValidationError", "code": "VALIDATION"}

    assert payload["python_plugin"] == {
        "name": "generic-py",
        "format": "python",
        "node_type": "generic_py_echo",
        "state": "enabled",
        "output": "py:hi",
    }

    decl = payload["declarative_plugin"]
    assert decl == {
        "name": "generic-decl",
        "format": "declarative",
        "entry": "plugin.yaml",
        "kinds": ["template", "prompt", "map", "if"],
        "node_types": ["decl_greeting", "decl_map", "decl_prompt", "decl_verdict"],
        "outputs": {
            "greeting": "hello hi",
            "prompt": "prompt:hello hi",
            "messages": [{"role": "user", "content": "prompt:hello hi"}],
            "echo_text": "hello hi",
            "verdict": "yes",
        },
    }

    assert payload["allowlist"] == {
        "legacy_no_format": {
            "allowlist_entry_had_format": False,
            "applied": ["generic-py"],
            "skipped": [],
            "failures": [],
            "output": "py:hi",
        },
        "explicit_format_mismatch": {"error_type": "PluginValidationError", "code": "VALIDATION"},
    }

    assert payload["declarative_hot_swap"] == {
        "integrity_gate": {"error_type": "PluginIntegrityError", "code": "INTEGRITY"},
        "after_refresh_before_reload_output": "hello hi",
        "after_reload_output": "hello hi v2",
        "old_graph_preserved": {"after_reload": "hello hi"},
    }

    assert payload["declarative_security"] == {
        "duplicate_key": {"error_type": "PluginValidationError", "code": "VALIDATION"},
        "template_file_escape": {"error_type": "PluginPathError", "code": "PATH_ESCAPE"},
        "resource_limit": {
            "error_type": "PluginValidationError",
            "code": "VALIDATION",
            "limit": "DECLARATIVE_MAX_YAML_LINES",
        },
    }

    assert payload["custom_loader"] == {
        "format_id": "widget",
        "detect_loader_selected": "widget",
        "inspect": {
            "name": "generic-widget",
            "format": "widget",
            "node_names": ["generic_widget_echo"],
            "dynamic_validated": True,
        },
        "enable_state": "enabled",
        "output": "widget:hi",
        "integrity_gate": {"error_type": "PluginIntegrityError", "code": "INTEGRITY"},
        "after_refresh_before_reload_output": "widget:hi",
        "after_reload_output": "widget:hi v2",
        "old_graph_preserved": {"after_reload": "widget:hi"},
        "coexists_builtin_python": {"inspect_format": "python", "output": "py:hi"},
        "ambiguity": {"error_type": "PluginValidationError", "code": "VALIDATION"},
        "mixed_builtin_entry": "python",
    }
```

（若 coder 在顶层多加字段，测试必须同步且不违背 §4「未列出的键不得出现」；建议严格照 §4。）

### 8.2 `test_plugin_generic_demo_explicit_home_is_reusable(tmp_path)`

```python
def test_plugin_generic_demo_explicit_home_is_reusable(tmp_path):
    """显式 --home 重跑 generic-demo 仍成功；场景 allowlist 在 home 子目录内，不污染 <home>/.loop-graph-core。"""
    home = tmp_path / "home"
    first = run_demo(home, "plugin", "generic-demo")
    second = run_demo(home, "plugin", "generic-demo")
    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    a = json.loads(first.stdout)
    b = json.loads(second.stdout)
    assert a["status"] == b["status"] == "ok"
    assert a["declarative_hot_swap"]["after_reload_output"] == "hello hi v2"
    assert b["declarative_hot_swap"]["after_reload_output"] == "hello hi v2"
    assert b["custom_loader"]["after_reload_output"] == "widget:hi v2"
    assert not (home / ".loop-graph-core").exists()
```

### 8.3 既有用例保护

- 不改 `test_plugin_demo_hot_swap_and_disable`（`1124-1147`）与 `test_plugin_demo_explicit_home_is_reusable`（`1150-1157`）的代码与断言；不改 `run_demo` / `run_cli`。

## 9. 文档同步

### 9.1 `docs/test-matrix.md:23`（plugins 行）

替换为（保留一行表格结构，列数不变）：

```md
| plugins（核心+CLI+热插拔+通用 loader/声明式） | 声明/校验、allowlist/hash/pinned bytes、reload/disable 代际、跨进程锁、CLI JSON/错误码、loader 注册表与格式检测、声明式四 kind、allowlist 旧格式/显式 format、自定义 loader | `tests/test_plugins_core.py` `tests/test_plugins_cli.py` `tests/test_plugins_declarative.py`；总剧本 `tests/test_full_demo.py::test_plugin_generic_demo_end_to_end`（`python -m full_demo plugin generic-demo`，D16 area `plugins-general`） |
```

`docs/test-matrix.md:25` full_demo 行可顺带在「插件/PPT demo」后补「通用插件 demo」（可选，不强制）。第 4 行的「最近一次全量读数」不改（main 验收时按实跑更新）。

### 9.2 `docs/plugins.md` §8（现 `241-249` 行）

在现有 `plugin demo` 段落之后、`## 9. 注意事项（务必遵守）` 之前**追加**（不动已有文字与标题）。追加内容 = 一个 `###` 小标题 + 一条 `powershell` 命令块 + 一段说明（如下 `~~~~md` 围栏内原文）：

~~~~md
### 通用插件系统验收演示（v0.10.0+）

```powershell
python -m full_demo plugin generic-demo
```

该演示在临时 home（或 `--home` 指定目录）的子目录内自包含运行，覆盖 v0.10.0 通用插件系统：loader 注册表与格式检测（`default_loaders` / `detect_plugin_format` / `loader_for_format` / `detect_loader`）、Python 与声明式插件（`template` / `prompt` / `map` / `if`）同级构图执行、allowlist 旧格式（无 `format`）与显式 `format` 一致性、声明式 pinned 哈希（模板漂移 `INTEGRITY` -> refresh/reload 后新图生效且旧编译图保留）、声明式安全门禁（重复 key / `template_file` 路径逃逸 / 资源上限）、自定义 `PluginLoader` 与内置 loader 共存及歧义 fail closed。与 `plugin demo`（v1 单文件 Python 插件热插拔）互补，输出均为单个 JSON 摘要。设计见 [ADR 22](design/22-plugin-loader-declarative-adr.md)。
~~~~

（`plugin demo` 旧段落保留；ADR 链接写法与 `docs/plugins.md:3` 现有链法一致。）

## 10. 门禁与验收对照

### 10.1 门禁命令（coder 自检 + main 验收同口径）

```powershell
$env:PYTHONPATH='src'; python -m pytest -q
python -m ruff check .
python -m mypy src
python scripts/check-compatibility.py
python scripts/check-demo-sync.py
$env:PYTHONPATH='src;examples'; python -m full_demo plugin demo
$env:PYTHONPATH='src;examples'; python -m full_demo plugin generic-demo
```

- 后两条手动跑需要 `PYTHONPATH` 含 `src` 与 `examples`（与 `tests/test_full_demo.py:54-60` 一致）；`pytest` 一条覆盖两条 demo 的总剧本断言。
- `check-compatibility.py` 要求 `src/` 零改动（本任务天然满足）。
- `check-demo-sync.py` 通过依赖 §2.1 字面量注册、§7 四要素、§8 测试函数名。

### 10.2 验收要求 → 产物对照

| requirements 判据 | 落点 |
|---|---|
| 旧 demo 零回归 | `plugin.py` 旧代码未动；`tests/test_full_demo.py:1124-1157` 原样 |
| 新命令契约 | §2.1 注册、§2.2 入口、§3.2 幂等 |
| a loader 注册表 | `loaders.*`（§4/§5.1） |
| b 双 loader 同级构图 | `python_plugin.*`、`declarative_plugin.*`（§5.2） |
| c allowlist 兼容 / 显式 format / 多入口 | `allowlist.*`、`loaders.multi_entry_conflict`（§5.1/§5.3/§5.4） |
| d 声明式 pinned 哈希 | `declarative_hot_swap.*`（§5.2） |
| e 声明式安全门禁 | `declarative_security.*`（§5.5） |
| f 自定义 loader | `custom_loader.*`（§5.6/§6） |
| D16 登记 | §7 |
| 总剧本测试 | §8 |
| 文档同步 | §9 |
| 白名单未越界 | §1.2（`coding-result.md` 记录 `git status --short` 读数） |

## 11. 风险与注意

1. **`template_file` 逃逸错误码**：按实现实测为 `PATH_ESCAPE`（`PluginPathError`，`manifest.py:450-465` + `errors.py:107-110`），不是 `VALIDATION`。main 口述与代码不一致处已按代码为准固化进 §4/§5.5/§8；coder 若发现实测到 `VALIDATION` 说明读路径变了，停下回报，不要改断言硬凑。
2. **`enable` 的检查顺序**：`format` 一致性检查在 pinned 哈希检查**之前**（`manager.py:554-571`），所以 §5.4 改完 allowlist 的 `format` 后 `enable` 一定先报 `VALIDATION`；不要为了「更真实」先动 sha 导致断言飘。
3. **allowlist 路径写死风险**：约定 `<scenario_home>/.loop-graph-core/plugins.json`（默认 `app_dir`，`manager.py:187,366-374`）；不要改 `PluginManager` 的 `app_dir` 参数，避免路径约定与 §7/§8 不一致。
4. **声明式 manifest 的 YAML 子集**：`"1"` 与 `"=="` 必须带引号；`0.1.0` 可裸写；不支持锚点/行内对象；重复 key 会被拒。写 manifest 时保持 §5.2 原文。
5. **`sync_from_disk` 的 `applied`**：新加载的条目进 `applied`、不进 `skipped`（`manager.py:1288-1300`）；`failures` 是 `SyncFailure` 对象，输出时只取 `f.code`。
6. **`inspect` 的 `node_names`**：声明式 `PluginInfo.node_names` 已按名称排序（`loader.py:378`）；`node_types` 断言顺序为 `["decl_greeting","decl_map","decl_prompt","decl_verdict"]`。
7. **`messages` 类型**：prompt 节点产出 `[{"role": "user", "content": ...}]`（`declarative.py:1073-1075`），JSON 可序列化；不要转成字符串。
8. **运行时体积与耗时**：`generic-demo` 只是本地临时目录读写 + minigraph 构图，秒级；禁止联网、禁止 sleep、禁止读环境变量里的真实 home。
9. **`ruff` 行宽/风格**：`plugin.py` 与测试文件需过 `ruff check .`（import 排序、未用变量）；`mypy src` 不覆盖 examples，但不要引入明显类型错误。
10. **DEMO_COVERAGE 与测试先后**：先写测试函数名再改 DEMO_COVERAGE（或同批落盘），否则 `check-demo-sync` 会因 `test_selector` 不存在而 FAIL。
11. **未决项**：无阻塞性未决；unmarked 目录在 `detect_plugin_format` 回退 `"python"` 属 ADR 22 §2.2 旧兼容语义，不是缺陷，已按此断言。
