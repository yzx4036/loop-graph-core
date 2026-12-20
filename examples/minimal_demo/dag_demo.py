"""per-task DAG 演示：demo 节点工厂、registry 与示例规格加载。

节点都是纯增量：`collect` 收集条目、`judge` 给出 `verdict`、`fix` 裁剪条目、
`report` 汇总。judge 的条件转移键是 `verdict` 而不是 `phase`：`phase` 是引擎
保留键（节点不得返回、始终等于当前节点），不能当业务分流键。

两个示例规格（`dags/happy_path.json` / `dags/fix_path.json`）用同一 registry：
前者 judge 判 ok 直达 report，后者条目超阈值先走 fix 再 report。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from loop_graph_core.graph.dag import (
    DagError,
    DagNode,
    DagSpec,
    NodeRegistry,
    PredicateRegistry,
)
from loop_graph_core.graph.spec import NodeFn

#: 示例规格目录（仓库内 `examples/minimal_demo/dags/`）。
DAGS_DIR = Path(__file__).resolve().parent / "dags"
#: 两个示例：同一 registry、不同分流（CLI 可 validate / run）。
EXAMPLE_SPECS = ("happy_path.json", "fix_path.json")
#: 判定函数演示规格：用 `when` 转移（CLI 的 dag validate / run 已注入 demo predicates）。
PREDICATE_SPEC = "predicate_path.json"

#: `dag run` 的 state 归并：notes 追加、保留最后 10 条。
DAG_REDUCERS = {"notes": lambda old, new: [*old, *new][-10:]}
#: `dag run` 回显字段。
DAG_RESULT_FIELDS = ("thread_id", "phase", "events", "verdict", "report", "fixed")


def collect_node(node: DagNode) -> NodeFn:
    """收集节点：把 params.items 追加进 state.items。"""
    items = list(node.params.get("items", ()))

    def collect(state: Mapping[str, Any]) -> dict[str, Any]:
        merged = [*state.get("items", ()), *items]
        return {"items": merged, "notes": [f"collect: {len(merged)} 项"]}

    return collect


def judge_node(node: DagNode) -> NodeFn:
    """判定节点：条目数超过 params.threshold 就判 fix，否则 ok。"""
    threshold = int(node.params.get("threshold", 2))

    def judge(state: Mapping[str, Any]) -> dict[str, Any]:
        count = len(state.get("items", ()))
        verdict = "fix" if count > threshold else "ok"
        return {"verdict": verdict, "notes": [f"judge: {verdict}（{count} 项）"]}

    return judge


def fix_node(node: DagNode) -> NodeFn:
    """修复节点：条目裁剪到 params.keep，并记一次修复。"""
    keep = int(node.params.get("keep", 1))

    def fix(state: Mapping[str, Any]) -> dict[str, Any]:
        items = list(state.get("items", ()))[:keep]
        fixed = int(state.get("fixed", 0)) + 1
        return {"items": items, "fixed": fixed, "notes": [f"fix: 裁剪到 {keep} 项"]}

    return fix


def report_node(node: DagNode) -> NodeFn:
    """汇总节点：把最终条目数与修复次数写进 report。"""

    def report(state: Mapping[str, Any]) -> dict[str, Any]:
        summary = f"{len(state.get('items', ()))} 项，fix×{state.get('fixed', 0)}"
        return {"report": summary, "notes": [f"report: {summary}"]}

    return report


def demo_registry() -> NodeRegistry:
    """内置 demo registry：collect / judge / fix / report。"""
    registry = NodeRegistry()
    registry.register("collect", collect_node)
    registry.register("judge", judge_node)
    registry.register("fix", fix_node)
    registry.register("report", report_node)
    return registry


def demo_predicates() -> PredicateRegistry:
    """内置 demo 判定函数：`needs_fix` = 条目数超过 2 条。

    判定函数读的是完整 state（不只 JSON 里写死的值），因此 DAG 仍保持可序列化：
    JSON 里只写 `{"when": "needs_fix"}`，实现由下游注册。
    """
    registry = PredicateRegistry()

    def needs_fix(state: Mapping[str, Any]) -> bool:
        return len(state.get("items", ())) > 2

    registry.register("needs_fix", needs_fix)
    return registry


def load_dag(path: str | Path) -> DagSpec:
    """读 JSON 规格并校验；文件 / JSON 错误都折成 `DagError`（CLI 统一退出码 1）。"""
    file = Path(path)
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except OSError as exc:
        raise DagError(f"读取 DAG 规格失败：{file}（{exc}）") from exc
    except json.JSONDecodeError as exc:
        raise DagError(f"DAG 规格不是合法 JSON：{file}（{exc}）") from exc
    return DagSpec.from_dict(data)


__all__ = [
    "DAGS_DIR",
    "DAG_REDUCERS",
    "DAG_RESULT_FIELDS",
    "EXAMPLE_SPECS",
    "PREDICATE_SPEC",
    "demo_predicates",
    "demo_registry",
    "load_dag",
]
