# 第 4 册：让自己的产品支持插件

> 目标：你做的产品也允许用户加功能，但插件要符合你的产品规则，而不是让用户直接面对框架细节。

## 先分清两层

- **框架插件**：loop-graph-core 提供的通用机制（`Plugin`、`@plugin_node`、`PluginManager`）。
- **产品插件**：你的产品定义的"插件该做什么"（业务约定）。

推荐做法：**你定业务规则，底层复用框架插件机制。**

## 第 1 步：先只开放 1 个扩展点

不要一次开放很多。先想清楚：用户最想改你产品的哪一步？

| 产品 | 可以开放的扩展点（节点类型） |
|---|---|
| PPT 工具 | `ppt_outline`（大纲生成） |
| 客服工具 | `reply_strategy`（回复策略） |
| 修 bug 工具 | `verifier`（验证器） |

框架 v1 的扩展点叫 `node_factory`，已经够做这些。

## 第 2 步：给插件作者写一张"契约卡"

把规则写清楚，作者才不用猜：

```text
节点类型：ppt_outline
输入 state：topic (str)
输出：{"outline": [{"title": "...", "bullets": ["..."]}]}
可配参数：style（可选）
```

## 第 3 步：给一个最小模板

```python
from loop_graph_core.plugins import Plugin, plugin_node


@plugin_node("ppt_outline")
def build_outline(node):
    def run(state):
        topic = state.get("topic", "未命名")
        return {"outline": [{"title": topic, "bullets": ["要点1", "要点2"]}]}
    return run


PLUGIN = Plugin(name="my-ppt-outline", version="0.1.0", api_version="1")
```

用户复制就能改。

## 第 4 步：在产品里加载插件

```python
from loop_graph_core.graph import compile_graph
from loop_graph_core.graph.dag import DagSpec, build_graph
from loop_graph_core.plugins import PluginManager

manager = PluginManager(home="~/.my_product")
registry = manager.compose_registry()  # 已启用的插件节点会合并进来

dag = DagSpec.from_dict({
    "entry": "outline",
    "nodes": [
        {"id": "outline", "type": "ppt_outline", "params": {}},
    ],
    "edges": [],
})

spec = build_graph(dag, registry)
graph = compile_graph(spec, max_steps=20)
print(graph.invoke({"topic": "我的产品"}))
```

## 第 5 步：给产品用户一个简单流程

```bash
my-product plugin inspect ./my_outline_plugin.py --json
my-product plugin enable my-outline --path ./my_outline_plugin.py --json
my-product run --topic "我的产品"
```

你可以直接复用框架的插件 CLI，也可以包一层自己的命令。

## 第 6 步：热插拔怎么用

- 改完插件先 `validate`。
- 再 `reload`。
- 正在跑的任务继续用旧版本，新任务才用新版本。
- 新版本失败会回滚。

## 参考示例

`examples/full_demo/commands/ppt.py` 就是一个完整例子：

```bash
python -m full_demo ppt demo
```

它演示了：插件提供 PPT 节点 -> DAG 编排 -> 输出 Markdown -> 热插拔换主题。

## 自测清单

- [ ] 我定义了清晰的输入/输出契约
- [ ] 我只开放了少量扩展点
- [ ] 我给了插件模板
- [ ] 我有 validate / enable / reload 流程
- [ ] 我写了测试（正常路径 + 坏插件 + 热插拔）
