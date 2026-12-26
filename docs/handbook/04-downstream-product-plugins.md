# 第 4 册：下游产品如何开发适合他自身的插件

> 目标：你做的产品也想支持插件，但插件要"长得像你的产品"，而不是让用户直接面对框架细节。

## 先分清两层

- **框架插件**：框架认识的 `Plugin` / `@plugin_node`（通用机制）。
- **产品插件**：你的产品定义的"插件该做什么"（业务约定）。

好的做法是：**你定义业务约定，底层复用框架插件机制**。

## 第一步：定义你的产品需要什么扩展点

先别开放太多。选 1 个最有价值的点。

例子：
- PPT 产品：允许插件提供"大纲生成"节点
- 客服产品：允许插件提供"回复策略"节点
- 修 bug 产品：允许插件提供"验证器"节点

本框架 v1 提供的稳定扩展点是 `node_factory`。这已经够做很多事。

## 第二步：给插件作者一份"产品插件契约"

告诉插件作者：

1. 节点 type 名叫什么（比如 `ppt_outline`）
2. state 里会给你什么（比如 `topic`）
3. 你必须返回什么（比如 `outline`）
4. params 里有什么（比如 `theme`）

示例契约（PPT 产品）：

```text
节点类型：ppt_outline
输入 state：topic (str)
输出：{"outline": [{"title": "...", "bullets": ["..."]}]}
params：可选 style
```

契约写清楚，插件作者就不用猜。

## 第三步：提供一个最小插件模板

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

模板越短越好。用户复制就能跑。

## 第四步：在产品里加载插件

```python
from loop_graph_core.plugins import PluginManager
from loop_graph_core.graph.dag import DagSpec, build_graph
from loop_graph_core.graph import compile_graph

manager = PluginManager(home="~/.my_product")
registry = manager.compose_registry()  # 已启用插件会进来

dag = DagSpec.from_dict({
    "entry": "outline",
    "nodes": [
        {"id": "outline", "type": "ppt_outline", "params": {}},
        {"id": "slides", "type": "ppt_slides", "params": {}},
        {"id": "export", "type": "ppt_export", "params": {"theme": "blue"}},
    ],
    "edges": [["outline", "slides"], ["slides", "export"]],
})

graph = compile_graph(build_graph(dag, registry), max_steps=20)
result = graph.invoke({"topic": "我的产品介绍", "output_dir": "./out"})
```

## 第五步：决定哪些节点可插拔

不是所有节点都要开放。

建议：
- **核心安全/计费/权限节点**：产品自己写死。
- **风格/策略/模板节点**：开放给插件。
- **导出格式节点**：可以开放。

一句话：**稳定的骨架你管，变化的策略交给插件**。

## 第六步：给产品用户一套简单流程

```bash
# 安装/放入插件文件
my-product plugin inspect ./my_outline_plugin.py
my-product plugin enable my-outline --path ./my_outline_plugin.py
my-product run --topic "xxx"
```

你可以直接复用框架的插件 CLI 能力，也可以包一层自己的产品命令。

## 热插拔怎么用才安全

- 改完插件先 `validate`。
- 再 `reload`。
- 正在跑的任务不会被突然换掉；新任务才用新版本。
- 失败会回滚到旧版本。

这很适合"调主题/调策略/调模板"这类场景。

## 参考示例

本仓 `examples/full_demo/commands/ppt.py` 就是一个完整示例：
- 插件提供 PPT 节点
- DAG 编排流程
- 输出 Markdown 产物
- 热插拔切换主题

运行：

```bash
python -m full_demo ppt demo
```

## 给下游产品作者的检查表

- [ ] 我定义了清晰的 state 输入/输出契约
- [ ] 我只开放了少量扩展点
- [ ] 我给了插件模板
- [ ] 我有 validate/enable/reload 流程
- [ ] 我有测试（正常路径 + 坏插件 + 热插拔）
- [ ] 我没有让插件碰敏感密钥/核心权限
