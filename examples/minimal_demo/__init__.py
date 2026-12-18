"""最小 demo：entry → work → gate → END 的迭代图（可恢复、可人审）。

演示要点：

- `entry` 四入口分流（run / approve / reject / recover）；
- `work` 只用注入的 seeded RNG 与 clock，不碰系统时间 / 模块级随机；
- `gate` 落盘 `gate.json` 后 END，审批发生在下一次进程；
- `approve` → `finalize` → done；`reject` → 回 `work` 且 `gate_rejections+1`。
"""

from __future__ import annotations

__all__ = ["main"]

from .cli import main
