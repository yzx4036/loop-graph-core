# 第 0 册：先认识 10 个词

> 看不懂术语时，随时回来翻这一页。每个词都用大白话解释。

| 词 | 大白话解释 | 生活比喻 |
|---|---|---|
| **state** | 流程里要记住的数据，一个 Python 字典 | 办业务的材料袋，一路带着走 |
| **node / 节点** | 一个函数：读 state，做一件事，返回要更新的字段 | 一个办事窗口 |
| **graph / 图** | 节点和连线的组合，规定先后顺序和分支 | 办事流程图 |
| **edge / 边** | 从 A 节点走到 B 节点 | 窗口之间的指示箭头 |
| **entry** | 图的入口，第一个执行的节点 | 进门第一个窗口 |
| **END** | 图结束的标记 | 办完出门 |
| **gate / 门禁** | 流程暂停，等人工确认 approve / reject | 领导签字 |
| **home** | 存放运行数据（线程 state、快照、日志）的根目录 | 档案柜 |
| **thread / 线程** | 一次完整运行的所有记录，有唯一 `thread_id` | 一份独立档案 |
| **session** | 管理一次运行的入口：run / resume / inspect | 受理台 |
| **plugin / 插件** | 不改框架代码，额外加节点的方式 | 加装一个办事窗口 |
| **allowlist** | 允许启用的插件名单 | 准入名单 |
| **hot-plug / 热插拔** | 不重启程序，替换插件版本 | 换班不关门 |

## 先记住这句话

> 写一个流程 = 准备材料袋（state） + 写几个窗口（node） + 连线（graph）。

## 我有问题怎么办

- 不知道从哪开始：看 [README.md](README.md) 的学习路线。
- 想看代码：看 [01-use-modules.md](01-use-modules.md)。
- 想写插件：看 [02-develop-plugin.md](02-develop-plugin.md)。
- 想做产品：看 [03-build-downstream-product.md](03-build-downstream-product.md)。
