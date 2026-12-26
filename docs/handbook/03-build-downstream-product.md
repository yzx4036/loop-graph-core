# 第 3 册：怎么基于 loop-graph-core 开发下游产品

> 目标：把框架当底座，做一个你自己的产品（比如客服流程、题库系统、游戏工具、自动修复工具）。

## 先想清楚三件事

做下游产品前，先回答：

1. **你的"状态"里有什么？**（用户输入、当前步骤、结果、错误信息）
2. **每一步做什么？**（调模型、查库、算分、生成文件、等人确认）
3. **哪里必须停下来让人确认？**（发出去之前、花钱之前、改数据之前）

想清楚这三件事，图就好画了。

## 推荐的产品结构

```text
my_product/
  pyproject.toml
  src/my_product/
    __init__.py
    graph.py        # 定义节点和图
    state.py        # 定义 state 字段/校验
    nodes/          # 节点实现（业务逻辑）
    plugins/        # 产品自己的插件（可选）
    cli.py          # 产品 CLI
  tests/
```

原则：**业务逻辑放你的仓库**，框架只当底座。

## 可复制模板

仓库里放了一份最小模板：[`downstream-template/`](downstream-template/README.md)（含 `pyproject.toml`、`src/my_product/graph.py`、`cli.py`、`tests/test_smoke.py`）。复制后改包名即可开始。

## 第一步：定义 state

```python
# state.py
from typing import TypedDict

class MyState(TypedDict, total=False):
    topic: str
    outline: list[str]
    result: str
    status: str
```

小建议：字段越少越好，先跑通再加。

## 第二步：写节点

节点就是普通函数：拿到 state，返回要更新的字段。

```python
# nodes/build_outline.py
def build_outline(state):
    topic = state["topic"]
    return {"outline": [f"{topic} - 第1部分", f"{topic} - 第2部分"]}
```

## 第三步：把节点连成图

```python
# graph.py
from loop_graph_core.graph import GraphSpec, compile_graph
from .nodes.build_outline import build_outline

def build_my_graph():
    spec = GraphSpec(
        entry="outline",
        nodes={"outline": build_outline},
        edges={"outline": "END"},
    )
    return compile_graph(spec, max_steps=20)
```

## 第四步：接入会话（保存/恢复/审批）

```python
from loop_graph_core.runtime import Runtime
from loop_graph_core.clock import SystemClock
from loop_graph_core.interaction import AutoApproveInteraction
from loop_graph_core.session import run_thread

rt = Runtime(home="~/.my_product", clock=SystemClock(), interaction=AutoApproveInteraction())
# run_thread(...) 传入 graph 和初始 state
```

这样每次运行都会落盘，失败了能恢复，关键节点能等人确认。

## 第五步：按产品需要选模块

| 产品需求 | 加什么模块 |
|---|---|
| 只要跑流程 | `graph` |
| 要保存/恢复 | `store` + `session` |
| 要人工审批 | `gate` |
| 要调用模型 | `llm` |
| 要让用户扩展节点 | `plugins` |
| 要做代码补丁/自动修复 | `toolkit` |
| 要导出报告/产物 | `artifacts` |
| 要看运行指标 | `monitor` / `observability` |

不要一上来全用。先用最小集合跑通。

## 第六步：给你的产品做 CLI

你可以参考 `examples/full_demo` 的写法：用 `argparse` + `loop_graph_core.cli` 的约定（stdout JSON、stderr 报错、exit code 0/1）。

最小命令建议：
- `run`：跑一次
- `resume`：继续
- `inspect`：查看状态

## 下游产品要遵守的边界

- **别改框架源码**：框架升级靠 `pip`/tag，不靠本地魔改。
- **遵守兼容契约**：框架自 v0.7.0 起承诺向后兼容（ADR 20）。
- **state 字段自己管**：框架只管合并/保存，不懂你的业务含义。
- **敏感信息别进 state/产物**：key、token 放环境变量。

## 一个真实参考

本仓 `examples/full_demo` 就是一个“下游产品式”的示例：
- 有自己的 CLI
- 有自己的命令模块
- 用框架的 graph/session/store/llm/plugins 等能力
- 还有 `ppt demo` 展示“插件定制任务编排”

下一册见 [04-downstream-product-plugins.md](04-downstream-product-plugins.md)。
