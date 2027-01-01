# 三锻规则入口（自动生成，勿手改）

本项目的三锻协作规则**不在本仓维护**，唯一权威源在墨典：

    C:/Users/E_Ye/_KnowledgeBase/_01-coexistence/contexts/three-forge-spec.md

读法（按顺序，能定性就别全读）：
1. 先读该文件 §0–§2（定义 / 阶段表 / 状态链）—— 派单前必须知道自己在哪个 phase；
2. 派单前读 §3（文件契约）与 §7（门禁接入），任务书按 §3.4 内联；
3. 收口时读 §6（提交门）与 §3.5（acceptance.json），提交门跑 `threeforge_acceptance.py check --for-commit`；
4. 字段契约以 `C:/Users/E_Ye/_KnowledgeBase/scripts/threeforge/schema` 下的 schema 为准，文档只是摘要。

派单自检（本仓内执行）：

    python C:/Users/E_Ye/_KnowledgeBase/scripts/threeforge_check_task.py docs/.threeforge/tasks/<任务id> --strict

> 本文件由 `threeforge_spec_check.py --install` 生成；重新生成是幂等的，改规则请改墨典里的 spec。
