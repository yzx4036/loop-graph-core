# 第 1 册：一步步用框架写流程

> 这一册是"动手课"。每一课都有一小段代码，照着敲、跑出结果，再看下一课。
> 建议新建一个空目录，每课保存成 `lesson1.py`、`lesson2.py` 这样跟着做。

## 第 0 课：跑通一个最小图（5 分钟）

新建 `lesson0.py`：

```python
from loop_graph_core.graph import GraphSpec, compile_graph


def work(state):
    return {"result": state.get("n", 0) + 1}


spec = GraphSpec(
    entry="work",
    nodes={"work": work},
    edges={"work": "END"},
)

graph = compile_graph(spec, max_steps=10)
print(graph.invoke({"n": 1}))  # {'n': 1, 'result': 2}
```

运行：

```bash
python lesson0.py
```

看到 `{'n': 1, 'result': 2}` 就成功了。恭喜，你已经写了第一张图。

**这一课记住 3 件事：**
- `nodes` 里的每个名字对应一个函数
- `entry` 是第一个执行的节点
- `edges` 说明下一步去哪，`"END"` 表示结束

## 第 1 课：state 就是"材料袋"

节点函数拿到 `state`（一个字典），**只返回要更新的字段**，框架帮你合并。

```python
def step_a(state):
    return {"a": 1}            # state 现在多了 a=1

def step_b(state):
    return {"b": state["a"] + 1}  # 能读到上一步写的 a

# 初始 state: {"a": 1, "b": 2}
```

要点：
- 返回一个 `dict`，不要直接改 `state`（改了也不会生效）
- 返回的字段会合并进 state，已有字段不被覆盖的话保留

## 第 2 课：把多个节点连起来

```python
from loop_graph_core.graph import GraphSpec, compile_graph

def step_a(state):
    return {"a": 1}

def step_b(state):
    return {"b": state["a"] + 1}

def step_c(state):
    return {"result": state["b"] * 10}

spec = GraphSpec(
    entry="step_a",
    nodes={"step_a": step_a, "step_b": step_b, "step_c": step_c},
    edges={"step_a": "step_b", "step_b": "step_c", "step_c": "END"},
)

final = compile_graph(spec, max_steps=10).invoke({})
print(final)  # {'a': 1, 'b': 2, 'result': 20}
```

执行顺序：`step_a -> step_b -> step_c -> END`。

## 第 3 课：加一个条件分支

```python
from loop_graph_core.graph import GraphSpec, compile_graph, END

def check(state):
    return {"ok": state.get("score", 0) >= 60}

def pass_node(state):
    return {"result": "通过"}

def retry_node(state):
    return {"result": "再来一次"}

def route(state):
    return "pass" if state.get("ok") else "retry"

spec = GraphSpec(
    entry="check",
    nodes={
        "check": check,
        "pass": pass_node,
        "retry": retry_node,
    },
    edges={"pass": END, "retry": END},
    conditional_edges={"check": route},
)

final = compile_graph(spec, max_steps=10).invoke({"score": 80})
# final["result"] == "通过"
```

要点：
- `conditional_edges` 的值是一个函数：读 state，返回下一个节点名（或 `END`）
- 有 `conditional_edges` 的节点不要同时写静态 `edges`

## 第 4 课：用 CLI 看"保存 / 恢复 / 审批"

不用写代码，直接用框架自带 demo：

```bash
# 跑到人工门禁停下（stdout 是 JSON）
python -m full_demo --home /tmp/lgc session run --thread-id demo-1 --seed 42

# 人工批准后继续
python -m full_demo --home /tmp/lgc session resume demo-1 --approve

# 查看状态和历史
python -m full_demo --home /tmp/lgc session inspect demo-1 --history
```

这三步背后就是三个能力：
- `run`：新开一个线程跑
- `resume`：从停下的地方继续（approve / reject / recover）
- `inspect`：看当前 state 和历史快照

如果你在 Windows PowerShell，把 `/tmp/lgc` 换成 `$env:TEMP\lgc`。

## 第 5 课：什么时候用哪个模块

先不用记全部，按需要加：

| 你想做什么 | 加这个模块 | 关键入口 |
|---|---|---|
| 跑流程 | `graph` | `GraphSpec`、`compile_graph` |
| 保存 / 恢复 / 人工审批 | `session` + `store` + `gate` | `run_thread`、`resume_thread`、`gate_node` |
| 调用模型 | `llm` | `load_config`、`build_llm` |
| 让别人扩展节点 | `plugins` | `Plugin`、`PluginManager` |
| 补丁 / 调试 / 产物 / 观测 | `toolkit` / `debug` / `artifacts` / `monitor` | 见模块地图 |

需要看完整模块列表时，再翻 [../modules.md](../modules.md)。

## 自测清单

- [ ] 我能不看代码说出 state / node / graph 是什么
- [ ] 我能写一个 2 个节点的流程并跑出结果
- [ ] 我知道条件分支写在 `conditional_edges` 里
- [ ] 我跑过 `session run` 和 `session resume`

下一册见 [02-develop-plugin.md](02-develop-plugin.md)。
