"""loop_graph_core：LangGraph 优先、零依赖可降级的迭代图框架。

从 `bugfix-loop` 与 `game-design-workbench` 两个下游业务仓提取并反哺：
默认引擎是真正的 LangGraph（`graph.engine`），未安装时自动降级为
本包内置的 minigraph 执行器；两者共享同一套 state 语义（parity 由测试锁定）。
"""

from __future__ import annotations

from .store import tenant_app_dir, validate_tenant_id

__version__ = "0.10.0.dev0"

__all__ = ["__version__", "tenant_app_dir", "validate_tenant_id"]
