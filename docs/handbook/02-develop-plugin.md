# 第 2 册：怎么开发插件

> 目标：不改框架源码，给框架加一个新节点。

## 你要先理解的规则

- 插件只是在**注册节点工厂**（v1 扩展点是 `node_factory`）。
- 插件默认**不启用**。必须显式 `enable`（写入 allowlist）。
- `validate/enable/reload/test` 会执行插件代码（受信代码才行）；`inspect/list/status/watch` 不执行。
- 这是进程内受信插件模型：**没有沙箱**。不要加载不信任的插件。

## 最小插件（单文件）

新建 `my_plugin.py`：

```python
from loop_graph_core.plugins import Plugin, plugin_node

@plugin_node("say_hello")
def build_say_hello(node):
    # node.params 可以拿到 DAG 里传进来的参数
    name = (node.params or {}).get("name", "world")

    def run(state):
        return {"message": f"hello, {name}"}

    return run

PLUGIN = Plugin(name="hello-plugin", version="0.1.0", api_version="1")
```

就这样。一个插件 = 一个 `PLUGIN` + 一个或多个 `@plugin_node`。

## 用 CLI 管理插件

```bash
# 1. 看看插件长什么样（不执行代码）
python -m loop_graph_core.plugins inspect ./my_plugin.py --json

# 2. 校验（会执行插件代码，做动态检查）
python -m loop_graph_core.plugins validate ./my_plugin.py --json

# 3. 启用（写入 allowlist + 记录 hash）
python -m loop_graph_core.plugins enable hello-plugin --path ./my_plugin.py --home /tmp/lgc --json

# 4. 查看状态
python -m loop_graph_core.plugins status hello-plugin --home /tmp/lgc --json
```

## 在代码里把插件节点跑起来

```python
from loop_graph_core.graph import GraphSpec, compile_graph
from loop_graph_core.plugins import PluginManager

manager = PluginManager(home="/tmp/lgc")
# compose_registry() 会把已启用插件节点合并进来
registry = manager.compose_registry()

# 直接用 GraphSpec（简单场景）
# 如果你用 DAG 构图，也可以把 registry 交给 build_graph(...)
from loop_graph_core.graph.dag import DagSpec, build_graph

dag = DagSpec.from_dict({
    "entry": "hello",
    "nodes": [{"id": "hello", "type": "say_hello", "params": {"name": "小贤哥"}}],
    "edges": [],
})
spec = build_graph(dag, registry)
graph = compile_graph(spec, max_steps=10)
print(graph.invoke({}))  # {'message': 'hello, 小贤哥'}
```

## 热插拔（改了插件，不重启宿主）

```bash
# 改完 my_plugin.py 后，重新校验并刷新 hash
python -m loop_graph_core.plugins reload hello-plugin --path ./my_plugin.py --home /tmp/lgc --json
```

注意：
- 旧的已编译图继续用旧版本（安全，不打断正在跑的任务）。
- 新编译的图才会用新版本。
- 如果新版本校验失败，会回滚，旧版本继续生效。

## 常见错误码

| code | 含义 | 怎么办 |
|---|---|---|
| `VALIDATION` | 插件声明/结构不合法 | 检查 `PLUGIN`、节点名、参数 |
| `INTEGRITY` | 文件内容和 allowlist hash 不一致 | 确认改动后 `enable --refresh` 或 `reload` |
| `DISABLED` | 插件没启用 | 先 `enable` |
| `NOT_FOUND` | 路径或插件不存在 | 检查 `--path` / 名字 |
| `API_VERSION` | api_version 不支持 | 用 `"1"` |

## 插件开发清单

- [ ] 只用受信代码
- [ ] `PLUGIN.name` 稳定、唯一
- [ ] `api_version="1"`
- [ ] 节点函数返回 dict（要更新的 state 字段）
- [ ] 改动后走 `validate` / `reload`
- [ ] 给插件写测试（至少：能加载、能执行、热插拔后新旧行为正确）

下一册见 [03-build-downstream-product.md](03-build-downstream-product.md)。
