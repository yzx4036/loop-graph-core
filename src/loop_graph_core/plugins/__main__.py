"""`python -m loop_graph_core.plugins <cmd>` 入口（ADR 21 §7.2）。"""

from __future__ import annotations

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
