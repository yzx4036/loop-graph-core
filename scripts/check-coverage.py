"""覆盖率模块级门禁：总门禁挡不住单个模块的低覆盖（审计 T01，#51）。

用法（CI 的 coverage 作业）::

    python -m pytest -q --cov=loop_graph_core --cov-report=json:coverage.json
    python scripts/check-coverage.py coverage.json

模块最低要求登记在 ``pyproject.toml`` 的 ``[tool.loop-graph-core.coverage]``：键是模块
路径后缀（如 ``toolkit/repo.py``），值是行覆盖率下限（%）。总门禁仍是
``[tool.coverage.report] fail_under``；本脚本负责「总体达标、关键模块失败路径没测」的缺口。

口径：

- **fail closed**：配置表缺失 / 为空、报告缺必需字段、模块在报告里找不到或匹配到多个
  路径，一律非零退出（门禁不得意外退化成空操作）；
- 阈值取本机与 CI 读数之下的安全值（缺口应是失败路径，不是平台差异）；
- ``graph/langgraph_engine.py`` 不登记：它的覆盖率取决于是否安装 langgraph，
  由 ``test-langgraph`` 作业覆盖；
- Python 3.10 没有 ``tomllib``：用 dev extra 声明的 ``tomli`` 兼容。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

#: 表在 pyproject 里的位置。
CONFIG_TABLE = ("tool", "loop-graph-core", "coverage")


def load_minimums(pyproject: Path) -> dict[str, float]:
    """读模块最低覆盖率表。

    缺失或为空是**配置错误**（抛 `ValueError`）：门禁不能因为配置丢了就变成空操作。
    """
    data: object = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    for key in CONFIG_TABLE:
        if not isinstance(data, dict) or key not in data:
            raise ValueError(f"{pyproject} 缺少 [{'.'.join(CONFIG_TABLE)}] 配置表")
        data = data[key]
    if not isinstance(data, dict) or not data:
        raise ValueError(f"[{'.'.join(CONFIG_TABLE)}] 必须是非空表")
    minimums = {str(name): float(value) for name, value in data.items()}
    if any(value < 0 or value > 100 for value in minimums.values()):
        raise ValueError(f"覆盖率下限必须在 0–100 之间：{minimums}")
    return minimums


def main(argv: list[str] | None = None) -> int:
    """检查覆盖率 JSON，返回进程退出码（0 = 全部达标，1 = 配置或读数有问题）。"""
    args = list(sys.argv[1:] if argv is None else argv)
    report = Path(args[0] if args else "coverage.json")
    pyproject = Path(args[1] if len(args) > 1 else "pyproject.toml")

    if not report.is_file():
        print(f"覆盖率报告不存在：{report}（先跑 pytest --cov-report=json:{report.name}）")
        return 1
    try:
        minimums = load_minimums(pyproject)
    except ValueError as exc:
        print(f"模块级覆盖率配置无效：{exc}")
        return 1

    data = json.loads(report.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        print(f"覆盖率报告缺少 files 字段：{report}")
        return 1
    totals = data.get("totals")
    if not isinstance(totals, dict) or "percent_covered" not in totals:
        print(f"覆盖率报告缺少 totals.percent_covered：{report}")
        return 1
    files = {
        str(name).replace("\\", "/"): float(entry["summary"]["percent_covered"])
        for name, entry in data["files"].items()
    }

    problems: list[str] = []
    for module, minimum in sorted(minimums.items()):
        matches = [percent for name, percent in files.items() if name.endswith(module)]
        if not matches:
            # 只用后缀匹配时，同名路径可能匹配到多个；不做「取最高」，直接失败（O2）。
            problems.append(f"{module}: 未出现在覆盖率报告里（改名或未被 import？）")
            continue
        if len(matches) > 1:
            problems.append(f"{module}: 匹配到 {len(matches)} 个报告路径（后缀不唯一，请用更具体的键）")
            continue
        percent = matches[0]
        status = "ok" if percent >= minimum else "FAIL"
        print(f"{status:4}  {module:<28} {percent:6.2f}%  (最低 {minimum:.0f}%)")
        if percent < minimum:
            problems.append(f"{module}: {percent:.2f}% < {minimum:.0f}%")

    total = float(totals["percent_covered"])
    print(f"总计 {total:.2f}%（模块级检查 {len(minimums)} 项）")
    if problems:
        print("\n模块级覆盖率不达标：", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
