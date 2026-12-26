"""兼容性门禁：自 v0.7.0 起禁止破坏性升级（ADR 20）。

比较当前 `src/loop_graph_core` 的公开 API 与冻结基线
`docs/.compatibility/baseline-v0.7.0.json`：

- 基线模块必须仍存在；
- 基线公开函数 / 类 / 方法必须仍存在且签名向后兼容（参数名、位置、种类、默认值不变；
  新增参数必须可选）；
- 基线公开常量必须仍存在（值可扩展，如 PROVIDERS 增加枚举值）；
- 基线 `__all__` 必须是当前 `__all__` 的子集。

只做静态 AST 比较，不导入模块、不依赖可选引擎。

Usage:
  python scripts/check-compatibility.py                 # 门禁检查（CI/release）
  python scripts/check-compatibility.py --record        # 显式刷新基线（仅 main 批准）
"""
from __future__ import annotations

import argparse
import ast
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src" / "loop_graph_core"
BASELINE_DIR = REPO_ROOT / "docs" / ".compatibility"
DEFAULT_BASELINE = BASELINE_DIR / "baseline-v0.7.0.json"


def _parameter_list(node: ast.arguments) -> list[dict[str, Any]]:
    """把 AST 参数表标准化为可比较的列表。"""
    defaults = [None] * (len(node.posonlyargs) + len(node.args) - len(node.defaults)) + [
        ast.unparse(d) for d in node.defaults
    ]
    result: list[dict[str, Any]] = []
    for arg, default in zip([*node.posonlyargs, *node.args], defaults):
        result.append({"name": arg.arg, "kind": "posonly" if arg in node.posonlyargs else "pos", "default": default})
    if node.vararg:
        result.append({"name": node.vararg.arg, "kind": "vararg", "default": None})
    for arg, default in zip(node.kwonlyargs, [ast.unparse(d) if d else None for d in node.kw_defaults]):
        result.append({"name": arg.arg, "kind": "kwonly", "default": default})
    if node.kwarg:
        result.append({"name": node.kwarg.arg, "kind": "kwarg", "default": None})
    return result


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, Any]:
    return {"args": _parameter_list(node.args), "returns": ast.unparse(node.returns) if node.returns else None}


def _public_name(name: str) -> bool:
    return not name.startswith("_")


def _all_value(tree: ast.Module) -> list[str] | None:
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    try:
                        value = ast.literal_eval(stmt.value)
                    except (ValueError, SyntaxError):
                        return None
                    if isinstance(value, (list, tuple, set)):
                        return sorted(str(x) for x in value)
    return None


def collect_api(src: Path = SRC, *, version: str = "0.7.0") -> dict[str, Any]:
    """收集公开 API 快照（模块 -> 函数/类/方法/常量/__all__）。"""
    snapshot: dict[str, Any] = {"schema": 1, "baseline_version": version, "modules": {}}
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src.parent)
        parts = rel.parts
        if parts[0] != "loop_graph_core" or any(p.startswith("_") for p in parts[1:]):
            continue
        module = ".".join(rel.with_suffix("").parts)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        entry: dict[str, Any] = {"functions": {}, "classes": {}, "constants": [], "all": _all_value(tree)}
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and _public_name(stmt.name):
                entry["functions"][stmt.name] = _signature(stmt)
            elif isinstance(stmt, ast.ClassDef) and _public_name(stmt.name):
                methods: dict[str, Any] = {}
                for child in stmt.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                        _public_name(child.name) or child.name == "__init__"
                    ):
                        methods[child.name] = _signature(child)
                entry["classes"][stmt.name] = {"methods": methods}
            elif isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Name) and target.id.isupper():
                        entry["constants"].append(target.id)
            elif (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.target.id.isupper()
                and stmt.value is not None
            ):
                entry["constants"].append(stmt.target.id)
        entry["constants"] = sorted(set(entry["constants"]))
        snapshot["modules"][module] = entry
    return snapshot


def _compatible_args(before: list[dict[str, Any]], after: list[dict[str, Any]]) -> list[str]:
    """检查参数向后兼容：基线参数全部保留、新增参数必须可选。"""
    problems: list[str] = []
    after_by_name = {p["name"]: p for p in after}
    for index, base in enumerate(before):
        current = after_by_name.get(base["name"])
        if current is None:
            problems.append(f"删除参数 {base['name']!r}")
            continue
        if current["kind"] != base["kind"]:
            problems.append(f"参数 {base['name']!r} 种类由 {base['kind']} 变为 {current['kind']}")
        if current["default"] != base["default"]:
            problems.append(f"参数 {base['name']!r} 默认值由 {base['default']!r} 变为 {current['default']!r}")
        # 位置参数相对顺序不得前移/后移到基线参数之后
        if base["kind"] in ("pos", "posonly"):
            base_pos = [p["name"] for p in before if p["kind"] in ("pos", "posonly")]
            curr_pos = [p["name"] for p in after if p["kind"] in ("pos", "posonly")]
            if base_pos != curr_pos[: len(base_pos)]:
                problems.append(f"位置参数顺序变化：{base_pos} -> {curr_pos[:len(base_pos)]}")
                break
    for p in after:
        if p["name"] in {b["name"] for b in before}:
            continue
        if p["default"] is None and p["kind"] not in ("vararg", "kwarg"):
            problems.append(f"新增必填参数 {p['name']!r}（{p['kind']}）")
    return problems


def _compatible_signature(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    problems = _compatible_args(before["args"], after["args"])
    if before["returns"] != after["returns"]:
        problems.append(f"返回标注由 {before['returns']!r} 变为 {after['returns']!r}")
    return problems


def check(baseline: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """返回所有破坏性变更；空列表 = 通过。"""
    problems: list[str] = []
    for module, base_entry in baseline["modules"].items():
        cur_entry = current["modules"].get(module)
        if cur_entry is None:
            problems.append(f"{module}: 删除公开模块")
            continue
        if base_entry.get("all"):
            missing = sorted(set(base_entry["all"]) - set(cur_entry.get("all") or []))
            if missing:
                problems.append(f"{module}: __all__ 删除导出 {missing}")
        base_functions = base_entry.get("functions", {})
        cur_functions = cur_entry.get("functions", {})
        base_classes = base_entry.get("classes", {})
        cur_classes = cur_entry.get("classes", {})
        base_constants = base_entry.get("constants", [])
        cur_constants = cur_entry.get("constants", [])
        for name, sig in base_functions.items():
            if name not in cur_functions:
                problems.append(f"{module}.{name}: 删除公开函数")
                continue
            for issue in _compatible_signature(sig, cur_functions[name]):
                problems.append(f"{module}.{name}: {issue}")
        for name, cls in base_classes.items():
            cur_cls = cur_classes.get(name)
            if cur_cls is None:
                problems.append(f"{module}.{name}: 删除公开类")
                continue
            cur_methods = cur_cls.get("methods", {})
            for method, sig in cls.get("methods", {}).items():
                if method not in cur_methods:
                    problems.append(f"{module}.{name}.{method}: 删除公开方法")
                    continue
                for issue in _compatible_signature(sig, cur_methods[method]):
                    problems.append(f"{module}.{name}.{method}: {issue}")
        for const in base_constants:
            if const not in cur_constants:
                problems.append(f"{module}.{const}: 删除公开常量")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="v0.7.0+ compatibility gate")
    parser.add_argument("--baseline", default=None, help="单条基线路径；缺省检查 docs/.compatibility/baseline-*.json 全部")
    parser.add_argument("--record", action="store_true", help="刷新指定基线（仅 main 批准）")
    args = parser.parse_args(argv)

    if args.record:
        baseline_path = Path(args.baseline) if args.baseline else DEFAULT_BASELINE
        version = baseline_path.stem.removeprefix("baseline-").lstrip("v") or "0.7.0"
        snapshot = collect_api(version=version)
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(f"recorded baseline: {baseline_path} ({len(snapshot['modules'])} modules)")
        return 0

    baseline_paths = [Path(args.baseline)] if args.baseline else sorted(BASELINE_DIR.glob("baseline-*.json"))
    if not baseline_paths:
        print(f"error: no baseline found in {BASELINE_DIR}", file=sys.stderr)
        return 1
    current = collect_api()
    all_problems: list[str] = []
    for baseline_path in baseline_paths:
        if not baseline_path.is_file():
            print(f"error: baseline missing: {baseline_path}", file=sys.stderr)
            return 1
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
        for item in check(baseline, current):
            all_problems.append(f"[{baseline_path.name}] {item}")
    if all_problems:
        print("FAIL: breaking API change detected since v0.7.0:", file=sys.stderr)
        for item in all_problems:
            print(f"  - {item}", file=sys.stderr)
        print("Rule (ADR 20): v0.7.0+ must remain backward-compatible; add a new API instead.", file=sys.stderr)
        return 1
    for baseline_path in baseline_paths:
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
        print(f"compatibility ok: {baseline_path.name} ({baseline['baseline_version']}, {len(baseline['modules'])} modules)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
