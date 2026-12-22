"""按类别统计 JUnit XML 里的 skip（审计 T05，#51）。

用法：先让 pytest 生成 JUnit XML，再按 job 汇总::

    pytest -q --junitxml=junit.xml
    python scripts/skip-report.py junit.xml

输出：每个文件的 skip 原因 → 数量（按数量降序），以及被跳过用例的完整清单。
配合 ``tests/conftest.py`` 的 ``required`` 标记：能力可用还被跳过的用例会让会话失败，
本脚本只负责把「跳过了什么」在日志里摊开。
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path


def skipped_cases(path: Path) -> list[tuple[str, str]]:
    """返回 `[(用例名, skip 原因)]`（JUnit 里 <skipped message=...> 的 testcase）。"""
    root = ET.parse(path).getroot()
    cases: list[tuple[str, str]] = []
    for case in root.iter("testcase"):
        skipped = case.find("skipped")
        if skipped is None:
            continue
        name = f"{case.get('classname', '')}::{case.get('name', '')}".strip(":")
        reason = (skipped.get("message") or skipped.get("type") or "").strip() or "(无原因)"
        cases.append((name, reason))
    return cases


def main(argv: list[str] | None = None) -> int:
    """逐个 XML 打印 skip 汇总；文件不存在返回 1。"""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("用法：python scripts/skip-report.py <junit.xml> [...]")
        return 2
    missing = [name for name in args if not Path(name).is_file()]
    if missing:
        print(f"JUnit XML 不存在：{missing}（pytest 需要 --junitxml）")
        return 1
    for name in args:
        cases = skipped_cases(Path(name))
        print(f"\n== {name}：{len(cases)} skipped ==")
        counts = Counter(reason for _, reason in cases)
        for reason, count in counts.most_common():
            print(f"  {count:3d}  {reason}")
        for case, reason in cases:
            print(f"    - {case}  [{reason}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
