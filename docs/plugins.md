# 插件开发指南

> 面向 `loop-graph-core` 插件作者与宿主集成方。契约以代码与 [design/21-plugin-system-adr.md](design/21-plugin-system-adr.md)、[design/22-plugin-loader-declarative-adr.md](design/22-plugin-loader-declarative-adr.md) 为准。

## 1. 适用范围与安全边界

- 插件是**受信代码**：v1 不提供沙箱、权限隔离或资源配额强制执行。
- `validate` / `enable` / `reload` / `test` 等路径会执行插件入口代码（动态加载）；`inspect` / `list` / `status` / `watch` 只做静态/磁盘信息读取，不执行插件代码。
- 热插拔不会替换**活跃中的已编译图**。旧图继续使用旧 generation；新图在重新 `compose_registry() -> build_graph() -> compile_graph()` 后才会看到新插件。
- 插件 CLI（`python -m loop_graph_core.plugins ...`）只修改 allowlist，不会替换当前宿主进程内存里的 manager/图实例；宿主需要调用 `PluginManager.sync_from_disk()` 或 `watch()` 后再重建图。

## 2. 最小单文件插件（可复制）

目录结构（v1 只支持固定入口文件 `plugin.py`）：

```text
echo_plugin/
  plugin.py
```

`plugin.py`：

```python
from loop_graph_core.plugins import Plugin, plugin_node


@plugin_node("demo_echo")
def build_demo_echo(node):
    def run(state):
        return {"demo_echo": state.get("text", "") + ":v1"}

    return run


PLUGIN = Plugin(name="demo-echo", version="0.1.0", api_version="1")
```

说明：

- `@plugin_node("type")` 用于声明节点工厂；也可以用 `Plugin(..., nodes={"type": factory})` 显式传入（两者不可重复声明同一 type）。
- `PLUGIN` 必须是模块级 `Plugin(...)` 实例。
- v1 `api_version` 必须精确为字符串 `"1"`。
- `plugin.py` 应自包含；v1 不支持目录内相对导入/多模块插件包。

## 3. 可选 manifest（plugin.toml）

`plugin.toml` 可选；缺省时以 `plugin.py` 中的 `PLUGIN` 为准。若提供，字段需与 `PLUGIN` 一致。

```toml
name = "demo-echo"
version = "0.1.0"
api_version = "1"
entry = "plugin.py"
extension_points = ["node_factory"]
# permissions = ["fs.read"]
```

字段约束（v1）：

- `name` / `version` / `api_version` / `entry` / `extension_points` / `permissions` 为已知字段。
- `sha256` 禁止写在 manifest 中（权威哈希只在 allowlist）。
- `entry` 只能是 `"plugin.py"`。
- `extension_points` 只支持 `"node_factory"`（通用插件系统同样只内置该扩展点）。
- 未知字段会被忽略并告警（不建议依赖）。

## 3.1 声明式节点插件（plugin.yaml / plugin.json）

从 v0.10.0（#76）起，节点插件也可以是**纯声明式**的：不写 Python、不执行任意代码，与 Python 节点插件同级走 allowlist / hash / validate / enable / reload / watch / 热插拔全生命周期。

目录结构（`plugin.yaml` 与 `plugin.json` 必须有且只有一个；可选模板文件如 `prompt.md`）：

```text
greeting_plugin/
  plugin.yaml
  prompt.md        # 可选：被 template_file 引用的模板
```

`plugin.yaml`：

```yaml
name: greeting-plugin
version: 0.1.0
api_version: "1"
extension_points: [node_factory]
nodes:
  - name: render_greeting
    kind: template
    template: "Hello, {{user.name}}!"
    output: greeting
  - name: build_prompt
    kind: prompt
    template_file: prompt.md
    output: prompt
    role: user
    messages_output: messages
  - name: copy_fields
    kind: map
    mapping:
      copied_name: user.name
  - name: route
    kind: if
    condition:
      op: and
      args:
        - {op: "==", path: user.tier, value: gold}
        - {op: exists, path: user.name}
    output: tier_route
    then: vip
    else: normal
```

字段约束：

- 顶层允许字段：`name`、`version`、`api_version`（精确字符串 `"1"`）、`extension_points`、`nodes`、`permissions`。未知字段、`sha256` 字段、未知 kind / 节点字段一律 `VALIDATION` 拒绝。
- 节点 `kind` 白名单：`template`、`prompt`、`map`、`if`。
  - `template`：用 state 渲染字符串模板（安全占位符 `{{key}}` / `{{a.b}}`），写入 `output`（默认 `text`）。
  - `prompt`：生成 prompt 文本写入 `output`（默认 `prompt`）；可选 `role`（默认 `user`）与 `messages_output`（额外写 `[{"role", "content"}]` 列表）。不直接调外部 LLM。
  - `map`：`mapping` 是 `输出字段: 状态路径` 映射，缺省路径写 `null`。
  - `if`：`condition` 只允许白名单操作符 `==` / `!=` / `in` / `exists` / `and` / `or` / `not`；提供 `then` / `else` 时写入选中值，否则写入布尔结果到 `output`（默认 `result`）。
- `template` / `prompt` 必须且只能提供 `template`（内联字符串）或 `template_file`（同包相对路径）之一。`template_file` 必须是插件根内普通文件（不得 `..`、绝对路径或符号链接）。
- 模板只允许 `{{key}}` / `{{a.b}}` 安全状态路径占位符；`{% ... %}`、`{# ... #}`、函数调用、属性表达式、算术表达式等全部 `VALIDATION` 拒绝。
- **内容哈希**覆盖 manifest 与全部被引用模板文件的原始字节（按相对路径排序 + 长度前缀），漂移即 `INTEGRITY`，需 `--refresh` 重新固化 allowlist。
- **资源上限**（超限统一 `VALIDATION` 失败关闭，常量定义在 `loop_graph_core.plugins.declarative`）：
  - manifest 单文件 256 KiB；单模板 1 MiB；整包（manifest + 引用模板）8 MiB；
  - 引用模板文件最多 64 个；节点最多 256 个；
  - manifest / condition 嵌套深度最多 32；YAML 行数最多 4096。
- JSON manifest 拒绝重复 key（顶层与嵌套对象）；YAML manifest 同样拒绝重复 key。
- 模板/ manifest 读取使用 no-follow 打开 + 同 fd 身份校验 + 后检，读取期间被替换为符号链接或漂移即 `PATH_ESCAPE` / `INTEGRITY`。

## 3.2 通用加载抽象（PluginLoader）

- `PluginLoader` 协议：`format_id` / `can_load(path)` / `read_pinned(path)` / `inspect(pinned)` / `load(pinned, *, expected_name=None, expected_sha=None)`。
- 内置 `PythonPluginLoader`（`format_id="python"`）承载既有 `node_factory` 插件逻辑；`DeclarativePluginLoader`（`format_id="declarative"`）承载声明式插件。
- `default_loaders()` 返回 `[PythonPluginLoader(), DeclarativePluginLoader()]`；`detect_loader(path)` / `detect_plugin_format(path)` 按目录内固定文件名（`plugin.py` / `plugin.yaml` / `plugin.json`）自动选择格式。
- **唯一入口规则**（目录与直接入口文件一致）：同一目录最多只能存在一个入口标记（`plugin.py` / `plugin.yaml` / `plugin.json`），多个即时 `VALIDATION`；直接传入文件路径时该文件必须是目录内唯一标记。
- 无内置标记的目录 / 非标准入口文件不默认 Python，而是依次询问已注册 loader 的 `can_load(path)`：恰好一个匹配才选中，多个匹配 `VALIDATION`；无匹配且无任何 loader 认领的无标记目录保持 `NOT_FOUND`。
- `PluginManager(home, loaders=[...])` 可注入自定义 loader 注册表（默认即内置两者）。
- allowlist 条目可选 `format` 字段（增量扩展）；旧格式 `{"version":1,"enabled":{name:{"path","sha256"}}}` 继续完全兼容：缺失 `format` 时按路径自动检测；显式 `format` 必须命中已注册 loader 且与实际插件格式一致，未知或不匹配 `VALIDATION` 失败。

## 4. allowlist / hash / 生命周期命令

默认 allowlist 路径：`<home>/<app_dir>/plugins.json`（默认 app_dir 为 `.loop-graph-core`）。

核心模型：

- allowlist 记录的是 `{name: {path, sha256}}`（可选增量字段 `format`）；`sha256` 是 pinned 内容的权威校验值。
- `inspect`：静态检查（AST/manifest/声明式结构），不执行插件代码。
- `validate`：对 pinned bytes 做动态校验（Python 执行入口并校验 `PLUGIN`；声明式仅完整校验并构建节点工厂），不写 allowlist。
- `enable`：校验通过后写入 allowlist 并提交活跃 generation。
- `reload`：按 allowlist/pinned 内容重新校验并原子切换 generation（失败不破坏当前 active）。
- `reload --refresh`（CLI）/`enable(..., refresh=True)`：内容有意变更后更新 allowlist hash。
- `disable`：从 allowlist 移除并停用；已编译旧图不受影响，新图 resolve 会报 disabled。
- `status` / `list`：只读状态与发现信息。
- `test`：在临时 home 中执行 `enable -> compose_registry -> build_graph -> compile_graph -> invoke`。
- `watch`：轮询磁盘变化并输出 NDJSON 事件（不执行插件代码）。

## 5. 插件 CLI（AI 友好）

入口：`python -m loop_graph_core.plugins <command> ...`

全局参数：

- `--json`：stdout 输出恰好一条 JSON（成功或错误）；stderr 为空。`watch` 是例外，输出 NDJSON 事件流。
- `--home <home>`：指定 home（默认当前用户 home）；allowlist 位于 `<home>/.loop-graph-core/plugins.json`。

常用命令：

```powershell
# 生成最小骨架（可选 --manifest）
python -m loop_graph_core.plugins init demo-echo --path ./demo-echo --json

# 静态检查 / 动态校验
python -m loop_graph_core.plugins inspect ./demo-echo --json
python -m loop_graph_core.plugins validate ./demo-echo --json

# 启用 / 状态 / 列表
python -m loop_graph_core.plugins enable demo-echo --path ./demo-echo --home $env:TEMP\lgc-plugin --json
python -m loop_graph_core.plugins status demo-echo --home $env:TEMP\lgc-plugin --json
python -m loop_graph_core.plugins list --home $env:TEMP\lgc-plugin --json

# 测试执行（临时 home 内跑通 compose/build/compile/invoke）
python -m loop_graph_core.plugins test demo-echo --home $env:TEMP\lgc-plugin --state '{"text":"hello"}' --json

# 内容变更后 refresh + reload
python -m loop_graph_core.plugins reload demo-echo --refresh --home $env:TEMP\lgc-plugin --json

# 停用
python -m loop_graph_core.plugins disable demo-echo --home $env:TEMP\lgc-plugin --json

# 观察磁盘变化（NDJSON，直到 duration 结束输出 done）
python -m loop_graph_core.plugins watch --interval 1 --duration 5 --home $env:TEMP\lgc-plugin
```

退出码：始终 `0/1`（包括 usage 错误）。`--json` 错误格式固定为：

```json
{"ok": false, "command": "...", "plugin": "...", "error": {"code": "...", "message": "...", "details": {}}}
```

## 6. 错误码（稳定）

| code | 含义（摘要） |
|---|---|
| `USAGE` | 参数/用法错误 |
| `PATH_ESCAPE` | 路径越界或非法路径（如链接逃逸、非法 entry） |
| `INTEGRITY` | allowlist hash 与实际内容不一致，或读取期间漂移 |
| `API_VERSION` | `api_version` 缺失/非字符串/不是精确 `"1"` |
| `VALIDATION` | manifest/结构/节点声明等校验失败 |
| `NOT_FOUND` | 插件或路径不存在 |
| `DISABLED` | 插件未启用或已停用 |
| `RELOAD_FAILED` | reload/同步/执行阶段失败（按上下文给出 details） |
| `SUPERSEDED` | 并发更新导致本次提交被更新版本取代 |

## 7. Python API 最小用法（宿主侧）

```python
from pathlib import Path
from loop_graph_core.graph import DagSpec, build_graph, compile_graph
from loop_graph_core.plugins import PluginManager

manager = PluginManager(Path("./tmp-home"))
manager.enable("demo-echo", Path("./demo-echo"))

dag = DagSpec.from_dict({
    "schema_version": 1,
    "entry": "n1",
    "nodes": [{"id": "n1", "type": "demo_echo"}],
})

snapshot = manager.compose_registry()  # 不可变快照
graph = build_graph(dag, snapshot)
compiled = compile_graph(graph, max_steps=10, engine="minigraph")
result = compiled.invoke({"text": "hello"})
```

热插拔要点（宿主负责）：

- 变更后调用 `manager.reload(name)`（或 `sync_from_disk()` / `watch()` 驱动的同步流程）。
- 重新 `compose_registry()` 并重建 `GraphSpec/CompiledGraph`；不要期望替换已在执行的旧图。

## 8. full_demo 插件演示

仓库内可直接运行（不修改 allowlist 外的真实宿主状态，demo 使用临时 home）：

```powershell
python -m full_demo plugin demo
```

该演示会展示：v1 启用并执行 -> 改写为 v2 后拒绝漂移（`INTEGRITY`）-> refresh/reload 切到 v2 -> disable 后新图 resolve 报 `DISABLED`，同时旧编译图输出保持不变。

### 通用插件系统验收演示（v0.10.0+）

```powershell
python -m full_demo plugin generic-demo
```

该演示在临时 home（或 `--home` 指定目录）的子目录内自包含运行，覆盖 v0.10.0 通用插件系统：loader 注册表与格式检测（`default_loaders` / `detect_plugin_format` / `loader_for_format` / `detect_loader`）、Python 与声明式插件（`template` / `prompt` / `map` / `if`）同级构图执行、allowlist 旧格式（无 `format`）与显式 `format` 一致性、声明式 pinned 哈希（模板漂移 `INTEGRITY` -> refresh/reload 后新图生效且旧编译图保留）、声明式安全门禁（重复 key / `template_file` 路径逃逸 / 资源上限）、自定义 `PluginLoader` 与内置 loader 共存及歧义 fail closed。与 `plugin demo`（v1 单文件 Python 插件热插拔）互补，输出均为单个 JSON 摘要。设计见 [ADR 22](design/22-plugin-loader-declarative-adr.md)。

## 9. 注意事项（务必遵守）

- 不要把不受信代码当插件加载；Python 插件执行即拥有进程内代码执行能力（声明式插件不执行代码，但仍受信内容边界约束）。
- 声明式插件不执行代码、不做动态 import、不做表达式 eval；不要依赖模板里写表达式或脚本。
- 不要把 `sha256` 写进 `plugin.toml` / `plugin.yaml` / `plugin.json`；以 allowlist 为准。
- 不要假设 `enable/reload` 会影响已编译活跃图；活跃图只会保持旧行为。
- 不要在 Python 插件里依赖目录内相对导入（v1 不支持）。
- 处理冲突时优先看 `error.code`，不要只靠 message 文本匹配。
