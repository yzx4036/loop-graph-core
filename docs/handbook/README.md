# loop-graph-core 手册

这套手册用"人话"讲清楚怎么用这个框架。每册只讲一件事，可以按顺序读，也可以直接跳到你需要的那一册。

## 分册

| 册 | 你想解决什么问题 | 文件 |
|---|---|---|
| 第 1 册 | 我想知道框架里有哪些模块，分别怎么用 | [01-use-modules.md](01-use-modules.md) |
| 第 2 册 | 我想给框架写一个插件 | [02-develop-plugin.md](02-develop-plugin.md) |
| 第 3 册 | 我想基于这个框架做自己的产品 | [03-build-downstream-product.md](03-build-downstream-product.md) |
| 第 4 册 | 我的产品也想让别人写插件，怎么设计 | [04-downstream-product-plugins.md](04-downstream-product-plugins.md) |

## 一句话认识框架

`loop-graph-core` 帮你把"一件要反复做、要能停下来等人确认、出错还能恢复"的流程，写成一张可运行的图。

你只需要定义三件事：

1. **状态**：流程里要记住什么（一个 dict）。
2. **节点**：每一步做什么（一个函数，输入 state，返回要更新的字段）。
3. **连线**：下一步去哪（普通边 / 条件边 / 并行边）。

剩下的执行、保存、恢复、人工确认、日志，框架帮你处理。

## 先跑起来

```bash
pip install -e ".[dev]" -e examples/full_demo
python -m full_demo --home /tmp/lgc session run --thread-id demo-1 --seed 42
python -m full_demo --home /tmp/lgc session resume demo-1 --approve
```

更多细节见 [../quickstart.md](../quickstart.md)。
