"""full_demo：单 demo 总装（合并旧的两个下游 demo）。

一个包、一个 CLI、多种用法形态：`graph engine`、`session`（可恢复可人审）、
`dag`（JSON 规格编译执行）、`review`（内容评审循环）；`provider` / `demo`
是后续迭代（#18 / #19）的占位。

线程统一落在 `<home>/.full-demo/`：所有子命令共用同一个 app_dir。
"""

from __future__ import annotations

from .common import APP_DIR

__all__ = ["APP_DIR"]
