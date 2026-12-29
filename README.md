# loop-graph-core

一个"把流程跑起来，还能暂停、恢复、留痕"的 Python 小框架。

你可以把它理解成：**把一件复杂事情拆成几步，连成一张图，让程序按图执行**。
中间可以停下来等人确认，出错了可以从现场恢复。

## 这个框架适合什么

- 需要多步执行的流程（不是一次函数调用就完）
- 需要人工确认（比如发布前审批）
- 需要失败后恢复（不要从头再来）
- 需要把每次运行的状态保存下来
- 想让别人通过插件扩展你的流程

## 30 秒看懂

```python
from loop_graph_core.graph import GraphSpec, compile_graph

def work(state):
    return {"result": state.get("n", 0) + 1}

graph = compile_graph(
    GraphSpec(entry="work", nodes={"work": work}, edges={"work": "END"}),
    max_steps=10,
)
print(graph.invoke({"n": 1})["result"])  # 2
```

## 先跑通 demo

```bash
pip install -e ".[dev]" -e examples/full_demo
python -m full_demo --home /tmp/lgc session run --thread-id demo-1 --seed 42
python -m full_demo --home /tmp/lgc session resume demo-1 --approve
python -m full_demo ppt demo
```

## 手册（推荐从这里看）

| 册 | 内容 |
|---|---|
| [手册目录](docs/handbook/README.md) | 分册入口 |
| [第 1 册：使用框架模块](docs/handbook/01-use-modules.md) | graph/store/session/gate/llm/plugins 等怎么选、怎么用 |
| [第 2 册：开发插件](docs/handbook/02-develop-plugin.md) | 写一个单文件插件、启用、热插拔 |
| [第 3 册：开发下游产品](docs/handbook/03-build-downstream-product.md) | 怎么基于本框架做自己的产品 |
| [第 4 册：下游产品插件](docs/handbook/04-downstream-product-plugins.md) | 你的产品如何让别人写插件 |

## 更多文档

- [快速上手](docs/quickstart.md)
- [使用说明](docs/usage.md)
- [模块地图](docs/modules.md)
- [开发指南](docs/development.md)
- [插件开发](docs/plugins.md)
- [测试矩阵](docs/test-matrix.md)
- [设计文档目录](docs/README.md)

## 当前状态

- 最新发布：**v0.10.0**（`0.11.0.dev0` 开发中）
- 自 `v0.7.0` 起遵守兼容升级契约（[ADR 20](docs/design/20-compatibility-contract.md)）：只做向后兼容升级。

## 许可证

[MIT](LICENSE)  2026 E_Ye
