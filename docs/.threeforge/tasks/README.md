# .threeforge 任务目录

三锻（A 编码 / B 对抗 / C 编排验收）的任务记录目录。本仓从 2026-12-21 起启用。

## 结构

```text
docs/.threeforge/
└── tasks/
    ├── README.md                      # 本文件
    ├── TODO.md                        # 台账：进行中 / 待办 / 已完成
    ├── _template/                     # 新任务照抄
    │   ├── task.json                  # 任务元数据（扩展字段一律 x- 前缀）
    │   ├── status.json                # 状态与批次结果
    │   └── requirements.md            # 背景 / 基线事实 / 范围 / 验收口径 / DoD
    └── <YYYYMMDD>-v<version>-<slug>/   # 每个迭代任务一个目录
```

## 命名

`<日期>-v<版本>-<slug>`，例如 `20261221-v035-demo`。版本对应当前发布列车（`v0.3.x`），
slug 用短横线小写英文。

## 状态链

`pending → implementing → acceptance →（failed → rework → acceptance 循环）→ accepted_pending_commit → committed_pending_report → completed`

另有 `blocked`（等外部）与 `dropped`（撤销）。每批（B1/B2/…）的结果写进 `status.json`
的 `batch_results`，含逐条实测输出与补丁摘要。

## 与其他真源的关系

- **迭代排期 / 发布**：`docs/design/05-milestones.md` + GitHub milestone
- **票与评论**：GitHub issue（正文之外的长内容进任务目录）
- **设计规格**：`docs/design/0N-*.md`
- **任务目录**：本目录，只放单次任务的执行记录，不放长期知识

## 启用规则

- 开一个新迭代任务时：复制 `_template/` → 按命名建目录 → 填 `task.json` 的 `x-issues` → 在 `TODO.md` 登记。
- 收尾时：`status.json → completed`，`TODO.md` 移入已完成区。
- 不把 `_template/` 当任务；校验脚本会跳过它。
