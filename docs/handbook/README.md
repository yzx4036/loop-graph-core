# loop-graph-core 手册

> 这套手册是给"第一次接触这个框架"的人写的。不要求你懂 LangGraph，也不要求你懂 Agent。
> 你只要会一点 Python（会写函数、会建字典）就能跟着走。

## 怎么读（按你的目标选一条路）

| 你的目标 | 建议路线 | 大约时间 |
|---|---|---|
| 只想看看能干什么 | 先跑下面的"5 分钟体验" | 5 分钟 |
| 想自己写一个流程 | 第 0 册（术语）→ 第 1 册（用模块） | 30 分钟 |
| 想写插件 | 第 1 册 → 第 2 册（开发插件） | 40 分钟 |
| 想基于它做产品 | 第 1 册 → 第 3 册（做下游产品） | 60 分钟 |
| 想让自己的产品支持插件 | 第 3 册 → 第 4 册（下游产品插件） | 30 分钟 |

## 先花 5 分钟体验一下

在仓库根目录执行：

```bash
pip install -e ".[dev]" -e examples/full_demo
python -m full_demo --home /tmp/lgc session run --thread-id demo-1 --seed 42
python -m full_demo --home /tmp/lgc session resume demo-1 --approve
python -m full_demo ppt demo
```

你会看到：
- 第一次 `run` 跑到门禁停住（`awaiting_approval`）
- `resume --approve` 继续跑完
- `ppt demo` 演示"用插件编排 PPT 任务 + 热插拔"

## 这套手册分册

| 册 | 讲什么 | 文件 |
|---|---|---|
| 第 0 册 | 10 个术语，先看懂人话 | [00-glossary.md](00-glossary.md) |
| 第 1 册 | 一步步用框架写流程 | [01-use-modules.md](01-use-modules.md) |
| 第 2 册 | 一步步写插件 | [02-develop-plugin.md](02-develop-plugin.md) |
| 第 3 册 | 一步步做自己的产品 | [03-build-downstream-product.md](03-build-downstream-product.md) |
| 第 4 册 | 让自己的产品支持插件 | [04-downstream-product-plugins.md](04-downstream-product-plugins.md) |

## 一句话认识这个框架

`loop-graph-core` 帮你把"一件要反复做、可能停下来等人确认、出错还能恢复"的事情，写成一张能运行的图。

你只需要写三样东西：

1. **state**：一个字典，装流程里要记住的数据。
2. **node**：一个函数，读 state，做一步，返回要更新的字段。
3. **graph**：把节点按顺序连起来，告诉程序先做谁、后做谁。

剩下的执行、保存、恢复、人工确认、日志，框架来做。

## 遇到不认识的词

先翻 [00-glossary.md](00-glossary.md)。还是不懂，带着具体问题和一段报错去提 issue。
