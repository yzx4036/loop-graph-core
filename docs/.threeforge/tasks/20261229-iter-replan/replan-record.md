# 2026-12-29 迭代重排记录

> 对象：GitHub 里程碑 + 票结构（非目录布局）；三处真源同步：GitHub milestones/issues、`docs/design/05-milestones.md`（live 路线图）、`docs/.threeforge/tasks/TODO.md`（台账）。
> 证据：`audit.json`（程序化回读断言全绿）。

## 触发

- #80（应用后端对接契约 + 参考适配层）建号后 `milestone=NULL`（游离票），违反「建 issue 必须立刻挂载里程碑」铁律。
- 路线图 `docs/design/05-milestones.md` 停在迭代 38（v0.10.0 已发布、迭代 39 #79 已交付但未入表）；台账 `TODO.md` 的待办行仍挂着 GitHub 已 CLOSED 的 #15 / #7，三线不一致。
- closed 里程碑 #37 / #38 是 #78→#77→#76 拆分遗留的 0/0 空壳，占用「迭代 39 / 迭代 40」号位；#79 作为 closed 票未挂任何里程碑。

## 全量 issue 表（2026-12-29）

| 号 | 状态 | 重排前里程碑 | 重排后里程碑 |
|---|---|---|---|
| #80 | OPEN | NULL（游离） | #39 迭代 40: 应用后端对接契约 + 参考适配层 |
| #31 | OPEN | #17 迭代 18: 发布与质量门禁（外部阻塞） | #40 并行线: PyPI Trusted Publishing（外部账号配置） |
| #79 | CLOSED | NULL（历史未挂） | #37（已完成）迭代 39: 通用插件系统验收 demo（#79） |
| #1–#78（除已关的其余） | CLOSED | 各自历史里程碑 | 不变（#15 / #7 确认 CLOSED，从台账待办移除） |

## 重排前后对照

| 项 | 重排前 | 重排后 |
|---|---|---|
| open 游离票 | 1（#80） | 0 |
| open 里程碑 | #6 backlog、#17 迭代 18 | #39 迭代 40（#80）、#40 PyPI 并行线（#31）、#6 backlog（0 issue） |
| closed 空壳占位 | #37「迭代 39: node_factory 迁移」、#38「迭代 40: 声明式节点插件」 | #37 改为已完成档并挂 #79；#38 改为「归档: 声明式节点插件（已并入迭代 38，空壳退号）」，让出 40 号 |
| #17 迭代 18 | open=1（#31） | closed（#31 迁出后 open=0，closed=2，改名「（已完成）迭代 18: 发布与质量门禁（#31 已迁出）」） |
| #6 backlog | 0/0 无描述 | 0/0，描述标「不计入在跑迭代数」，登记两项待裁决候选 |

## 依据与排序轴

- **口径先落**：#80 先固化后端对接契约与机器可读 Schema（B1），再做参考适配（B2），最后全量门禁与文档同步（B3）；失败只返工失败批。
- **外部周期分流**：#31 只卡 PyPI 索引发布（账号配置），迁出编码队列到并行线并写四段口径（已完成部分 / 推迟部分 / 恢复条件 / 影响面），不阻塞迭代 40；GitHub Release 与资产照常（v0.10.0 已发布）。
- **最小扰动**：不平移历史版本号；空壳退号而非删号；不新建无票迭代。待裁决候选（B 方案框架级 provider 扩展点、Web 工作台前端项目）只登记在 roadmap，待用户拍板后再立 ADR/票，不占施工队列。
- **两身体纪律**：重排只调整治理真源，不涉及代码改动；后续 #80 按三锻 A 写案 → coder 编码 → Codex 对抗 → main 验收提交执行。

## 写入位置与回读

- GitHub：PATCH #37/#38/#17/#6；POST 里程碑 #39/#40；PATCH issues #79→37、#80→39、#31→40；#80 / #31 各追加幂等重排评论（标记 `📌 重排 2026-12-29`）。
- 文档：`docs/design/05-milestones.md`（live 路线图 + 重排记录）、`docs/.threeforge/tasks/TODO.md`（台账）、`docs/README.md` 已有 05 索引。
- 程序化回读（`audit.json`）：`open_pure_issues=2`、`orphan_open=[]`、`open_by_milestone={"39":[80],"40":[31]}`、`closed_milestones_with_open_issues=[]`、`duplicate_iteration_titles=[]`、`closed_issues_without_milestone=[]`，四项断言全绿。

## 提交状态与待确认项

- 文档/台账变更随本次重排提交入库；GitHub 侧结构已生效并回读验证。
- 待确认：是否将「B 方案框架级 provider 扩展点」与「Web 工作台前端项目」正式立票并排入迭代 41+；当前仅作 roadmap 待裁决候选，未建票、未建里程碑。
