# 第 3 册：一步步做自己的产品

> 目标：基于 loop-graph-core 做一个能跑的最小产品（有自己的包、CLI、测试）。
> 这一册直接带你做一个"主题 -> 大纲"的小产品，再告诉你怎么加功能。

## 先想清楚 3 件事

做任何"流程型产品"之前，先写清楚：

1. **产品要记住什么？**（state 字段）
2. **每一步做什么？**（节点）
3. **哪一步必须停下来等用户确认？**（门禁）

想清楚这三件事，剩下的就是连线。

## 第 1 步：复制模板

仓库里已经有一份最小模板：`docs/handbook/downstream-template/`。

```bash
# 复制到你的工作目录，并改名成你的产品
cp -r docs/handbook/downstream-template my-product
cd my-product
```

模板结构：

```text
my-product/
  pyproject.toml
  src/my_product/
    __init__.py
    graph.py     # 节点 + 图
    cli.py       # 命令行入口
  tests/
    test_smoke.py
```

## 第 2 步：安装并跑起来

```bash
python -m venv .venv
# Windows: .venv\Scripts\Activate.ps1
# macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
python -m my_product run --topic "hello"
pytest -q
```

你会看到输出里有 `"status": "done"` 和 `"outline"` 列表。

## 第 3 步：看懂模板里的 graph.py

```python
from loop_graph_core.graph import GraphSpec, compile_graph


def build_outline(state):
    topic = str(state.get("topic", "未命名"))
    return {
        "outline": [f"{topic} - 背景", f"{topic} - 方案", f"{topic} - 下一步"],
        "status": "done",
    }


def build_spec() -> GraphSpec:
    return GraphSpec(
        entry="outline",
        nodes={"outline": build_outline},
        edges={"outline": "END"},
    )


def run(topic: str) -> dict:
    return compile_graph(build_spec(), max_steps=10).invoke({"topic": topic})
```

这就是全部：
- `build_outline` 是节点（读 state、返回更新）
- `build_spec` 是图定义
- `run` 负责编译和执行

## 第 4 步：加一个节点

比如加一个"润色"节点：

```python
def polish(state):
    lines = list(state.get("outline", []))
    return {"outline": [line + "（已润色）" for line in lines]}
```

然后把它加到图里：

```python
def build_spec() -> GraphSpec:
    return GraphSpec(
        entry="outline",
        nodes={"outline": build_outline, "polish": polish},
        edges={"outline": "polish", "polish": "END"},
    )
```

再跑一次 `python -m my_product run --topic "hello"`，就能看到润色后的结果。

## 第 5 步：接入保存 / 恢复（可选）

如果产品需要"中断后接着跑"，把 `build_spec()` 交给 `run_thread`：

```python
from pathlib import Path
from loop_graph_core.clock import SystemClock
from loop_graph_core.session import run_thread
from my_product.graph import build_spec

final = run_thread(
    build_spec(),
    {"topic": "hello"},
    home=Path("/tmp/my-product"),
    thread_id="demo-1",
    clock=SystemClock(),
    max_steps=20,
)
print(final["status"])
```

以后要"人工确认后再继续"时，在流程里加 `gate` 节点，再用 `resume_thread` 继续（完整示例见 `examples/full_demo` 的 session 命令）。

## 第 6 步：给产品写测试

```python
# tests/test_smoke.py
from my_product.graph import run


def test_run_returns_outline():
    result = run("demo")
    assert result["status"] == "done"
    assert result["outline"][0] == "demo - 背景"
```

每次改了图或节点，都先跑：

```bash
pytest -q
```

## 第 7 步：接下来可以加什么

按需要选，不要一次全加：

| 想要的能力 | 加什么 |
|---|---|
| 保存 / 恢复 / 审批 | `session` + `store` + `gate` |
| 调模型 | `llm`（支持 `none` / `mock` / `openai-compatible` / `anthropic`） |
| 让别人扩展节点 | `plugins`（看第 4 册） |
| 导出报告/产物 | `artifacts` |
| 看运行指标 | `monitor` / `observability` |

## 下游产品的边界

- 业务逻辑放在你自己的仓库，不要改框架源码。
- 框架自 `v0.7.0` 起只做兼容升级（ADR 20），可以放心依赖。
- 敏感信息（key/token）不要放进 state 或产物里。

## 自测清单

- [ ] 我能复制模板并跑出 `status: done`
- [ ] 我能加一个新节点并让它出现在图里
- [ ] 我知道怎么运行测试
- [ ] 我知道需要持久化时用 `run_thread`

下一册见 [04-downstream-product-plugins.md](04-downstream-product-plugins.md)。
