#!/usr/bin/env python3
"""从 docstring 生成 loop_graph_core 的 API 参考（pdoc → docs/api/）。

用法（仓库根目录）：

    python scripts/build-api-docs.py

- 只覆盖 loop_graph_core 的公共模块：子包按各自的 `__all__` 递归；
  顶级包没有 `__all__`，覆盖 src/loop_graph_core 下全部非私有模块。
  examples/ 与 tests/ 不在包内，不会进入产物。
- 输出目录 docs/api/ 每次先整体删除再生成，可反复运行（幂等）。
- 生成物不入库（见 .gitignore）；源是代码里的 docstring。
- 手写接口契约 docs/design/03-interfaces.md 仍然是设计真源，
  本产物是它的自动补充（对账方式见 docs/usage.md）。
- 需要 pdoc（dev extra）：pip install -e ".[dev]"。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
OUT = ROOT / "docs" / "api"
PACKAGE = "loop_graph_core"


def _ensure_deterministic_hash_seed() -> int | None:
    """固定 PYTHONHASHSEED 后重跑自身：pdoc 会打印 frozenset 默认值，
    集合迭代顺序随字符串哈希随机化变化，不固定则每次输出不同（不幂等）。"""
    if os.environ.get("PYTHONHASHSEED") == "0":
        return None
    env = dict(os.environ, PYTHONHASHSEED="0")
    return subprocess.call([sys.executable, *sys.argv], env=env)


def main() -> int:
    rerun = _ensure_deterministic_hash_seed()
    if rerun is not None:
        return rerun

    try:
        import pdoc
    except ImportError:
        print('缺少 pdoc：请先安装 dev 依赖（pip install -e ".[dev]"）', file=sys.stderr)
        return 1

    # 源码树优先：不要求先 pip install -e .，从仓库根直接可跑。
    sys.path.insert(0, str(SRC))
    # 项目 docstring 是 markdown（pdoc 16 的缺省是 reStructuredText）。
    pdoc.render.configure(docformat="markdown")

    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)

    pdoc.pdoc(PACKAGE, output_directory=OUT)

    files = sorted(p.relative_to(OUT) for p in OUT.rglob("*") if p.is_file())
    print(f"API docs generated: {len(files)} files -> {OUT}")
    for rel in files:
        print(f"  docs/api/{rel.as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
