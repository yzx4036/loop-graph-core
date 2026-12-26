# 第 1 册：怎么使用框架的模块

> 目标：知道每个模块是干什么的，什么时候该用它。

## 先记住一个最小用法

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
state = graph.invoke({"n": 1})
print(state["result"])  # 2
```

这就是核心：**定义节点 -> 连成图 -> 编译 -> invoke**。

## 模块地图（按你要做的事选）

### 1) 我想跑一张图

用 `graph`。

- `GraphSpec`：描述图（入口、节点、边）。
- `compile_graph`：把图编好。
- `END`：表示结束。

```python
from loop_graph_core.graph import GraphSpec, END, compile_graph
```

什么时候用：你已经知道流程长什么样，只想把它跑起来。

### 2) 我想把状态存下来、下次继续

用 `store` + `session`。

- `session.run_thread(...)`：新开一个线程跑。
- `session.resume_thread(...)`：从上次停下的地方继续（approve/reject/recover）。
- `store`：负责把 state 原子写到磁盘。

```python
from loop_graph_core.runtime import Runtime
from loop_graph_core.clock import SystemClock
from loop_graph_core.interaction import AutoApproveInteraction
from loop_graph_core.session import run_thread

rt = Runtime(home="~/.myapp", clock=SystemClock(), interaction=AutoApproveInteraction())
```

什么时候用：流程可能中断、需要人工确认、需要回看历史。

### 3) 我想在关键节点等人拍板

用 `gate`。

- `gate_node(...)`：到这里暂停，等 approve/reject。
- `GateConfig`：决定超时、默认动作。

什么时候用：发布前确认、危险操作确认、人工审核。

### 4) 我想接 LLM

用 `llm`。

- `none`：显式禁用 LLM（本地不绑定订阅时用）。
- `mock`：测试夹具。
- `openai-compatible` / `anthropic`：真实模型。

```python
from loop_graph_core.llm import load_config, build_llm

cfg = load_config({"LOOP_LLM_PROVIDER": "none"})  # 不启用 LLM
llm = build_llm(cfg)
```

什么时候用：节点里要调用模型；或者产品要支持“无 LLM / 自带网关 / 本地模型”三种模式。

### 5) 我想让流程能装插件

用 `plugins`。

- `Plugin` + `@plugin_node`：声明插件节点。
- `PluginManager`：发现、启用、热插拔。
- `python -m loop_graph_core.plugins ...`：CLI 管理。

什么时候用：你希望别人（或你自己）不改框架源码就能加新节点。

### 6) 我想做补丁/命令/调试等工具能力

用 `toolkit` / `debug` / `artifacts` / `monitor`。

- `toolkit`：补丁、进程、仓库、验证。
- `debug`：DAP/CDP 调试适配。
- `artifacts`：产物清单与导出。
- `monitor`：采样与观测。

什么时候用：你在做“自动修 bug / 自动检查 / 证据归档”这类产品。

### 7) 其他常用模块

- `config`：配置加载。
- `context`：检索代码/文档上下文。
- `decision`：结构化决策原语。
- `errors`：统一异常层级（`LoopGraphError`）。
- `clock`：时间注入（测试可复现）。
- `runtime`：把 home/clock/interaction 等运行时依赖打包。

## 一个实用的选择口诀

- 只跑流程：`graph`
- 要保存/恢复/审批：`graph + store + session + gate`
- 要模型：再加 `llm`
- 要扩展：再加 `plugins`
- 要做工程自动化：再加 `toolkit/debug/artifacts/monitor`

下一册见 [02-develop-plugin.md](02-develop-plugin.md)。
