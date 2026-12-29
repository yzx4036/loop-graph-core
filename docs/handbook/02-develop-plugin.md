# 第 2 册：一步步写一个插件

> 目标：不改框架代码，给框架加一个新节点。
> 这一册是动手课，建议新建一个空目录跟着做。

## 先记住 3 条规矩

1. 插件有两种格式：**Python Node 插件**（入口 `plugin.py`）与**声明式 Node 插件**（`plugin.yaml` / `plugin.json`，可带模板文件），二者同级走同一套生命周期。
2. 插件默认**不启用**，要显式 `enable`（写进 allowlist）。
3. Python 插件是受信代码，会执行 Python，**没有沙箱**；声明式插件不执行代码（只做安全模板渲染与白名单条件）。

## 第 1 步：写一个插件文件

新建目录 `hello_plugin/`，在里面建 `plugin.py`：

```python
from loop_graph_core.plugins import Plugin, plugin_node


@plugin_node("say_hello")
def build_say_hello(node):
    # node.params 可以拿到 DAG 里配的参数
    name = (node.params or {}).get("name", "world")

    def run(state):
        return {"message": f"hello, {name}"}

    return run


PLUGIN = Plugin(name="hello-plugin", version="0.1.0", api_version="1")
```

一个插件 = 一个 `PLUGIN` + 一个或多个 `@plugin_node`。

## 第 2 步：先静态检查（不执行代码）

```bash
python -m loop_graph_core.plugins inspect ./hello_plugin/plugin.py --json
```

`inspect` 只读文件、不执行插件代码，可以放心看结构。

## 第 3 步：动态校验（会执行代码）

```bash
python -m loop_graph_core.plugins validate ./hello_plugin/plugin.py --json
```

校验通过会看到 `"dynamic_validated": true` 之类的标记。

## 第 4 步：启用它

```bash
python -m loop_graph_core.plugins enable hello-plugin --path ./hello_plugin/plugin.py --home /tmp/lgc --json
python -m loop_graph_core.plugins status hello-plugin --home /tmp/lgc --json
```

说明：
- `enable` 会记录插件的路径和 sha256 哈希（allowlist）。
- `--home` 是数据目录，可以换成你自己的目录。
- Windows PowerShell 用 `$env:TEMP\lgc` 代替 `/tmp/lgc`。

## 第 5 步：在流程里用这个插件节点

新建 `run_plugin.py`：

```python
from loop_graph_core.graph import compile_graph
from loop_graph_core.graph.dag import DagSpec, build_graph
from loop_graph_core.plugins import PluginManager

manager = PluginManager(home="/tmp/lgc")
registry = manager.compose_registry()   # 把已启用插件的节点合并进来

dag = DagSpec.from_dict({
    "entry": "hello",
    "nodes": [
        {"id": "hello", "type": "say_hello", "params": {"name": "小贤哥"}}
    ],
    "edges": [],
})

spec = build_graph(dag, registry)
graph = compile_graph(spec, max_steps=10)
print(graph.invoke({}))   # {'message': 'hello, 小贤哥'}
```

运行：

```bash
python run_plugin.py
```

## 第 6 步：改插件 + 热更新

把 `plugin.py` 里的 `":v1"` 之类改成新内容后，重新校验并刷新：

```bash
# 先校验新版本
python -m loop_graph_core.plugins validate ./hello_plugin/plugin.py --json

# 刷新 allowlist 里的哈希，并重新加载
python -m loop_graph_core.plugins reload hello-plugin --path ./hello_plugin/plugin.py --home /tmp/lgc --json
```

热更新的效果：
- 已经编译好的旧图继续用旧版本（不打断正在跑的任务）。
- 新编译的图用新版本。
- 新版本校验失败会回滚，旧版本继续生效。

## 第 7 步：停用

```bash
python -m loop_graph_core.plugins disable hello-plugin --home /tmp/lgc --json
```

停用后新建的图找不到这个节点，旧已编译图不受影响。

## 另一种写法：声明式插件（不写 Python）

如果只需要拼模板、生成 prompt、映射字段或简单条件分支，可以只写 YAML/JSON：

```yaml
# greeting_plugin/plugin.yaml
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
    template_file: prompt.md      # 同目录模板文件，参与 sha256
    output: prompt
  - name: copy_fields
    kind: map
    mapping:
      copied_name: user.name
  - name: route
    kind: if
    condition:
      op: "=="
      path: user.tier
      value: gold
    output: tier_route
    then: vip
    else: normal
```

- 节点 `kind` 只允许 `template` / `prompt` / `map` / `if`；未知字段/kind 直接 `VALIDATION`。
- 模板占位符只允许 `{{key}}` / `{{a.b}}` 这种状态路径，不能写代码或表达式。
- 后续命令完全一样：`inspect` / `validate` / `enable --path ./greeting_plugin` / `test` / `reload` / `disable`。
- 改 `plugin.yaml` 或 `prompt.md` 后同样要先 `reload --refresh`（哈希漂移会报 `INTEGRITY`）。

## 常见错误怎么查

| 看到的 code | 意思 | 怎么解决 |
|---|---|---|
| `VALIDATION` | 插件声明/结构不对 | 检查 `PLUGIN`、节点名、返回值 |
| `INTEGRITY` | 文件内容变了但没刷新哈希 | 重新 `validate` 后 `reload`（或 `enable --refresh`） |
| `DISABLED` | 插件没启用 | 先 `enable` |
| `NOT_FOUND` | 路径或插件名不对 | 检查 `--path` 和名字 |
| `API_VERSION` | `api_version` 不支持 | 写成 `"1"` |

## 自测清单

- [ ] 我写的插件能通过 `inspect` 和 `validate`
- [ ] 我能在 DAG 里用插件节点并打印出结果
- [ ] 我知道改插件后要 `reload`，旧图不会被打断

下一册见 [03-build-downstream-product.md](03-build-downstream-product.md)。
