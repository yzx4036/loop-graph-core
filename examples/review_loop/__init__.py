"""review_loop：一个非游戏、非补丁领域的下游示例（内容评审循环）。

用途：验证 `loop-graph-core` 作为**启动脚手架**可复用——只写业务节点与路由，
线程存储 / 门禁 / 会话 / 快照 / 双引擎全部来自框架。

图：`entry`（四入口）→ `draft` → `review` →（通过）`gate` → END
                              └─（未通过且未超限）回 `draft`
     `approve` → `finalize` → END；`recover` → 失败 phase。
"""

from __future__ import annotations

from .cli import main

__all__ = ["main"]
