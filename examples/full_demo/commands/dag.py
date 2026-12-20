"""dag 子命令：per-task DAG 的校验、运行与查看（迁移自旧 demo 的 dag 部分）。

节点都是纯增量：`collect` 收集条目、`judge` 给出 `verdict`、`fix` 裁剪条目、
`report` 汇总。judge 的条件转移键是 `verdict` 而不是 `phase`：`phase` 是引擎
保留键（节点不得返回、始终等于当前节点），不能当业务分流键。

三个示例规格（`examples/full_demo/dags/`）共用同一 registry：
`happy_path` 判 ok 直达 report；`fix_path` 条目超阈值先走 fix；
`predicate_path` 用命名判定 `needs_fix`（`when` 转移）。
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from loop_graph_core.cli import emit_json
from loop_graph_core.graph import build_graph as build_dag_graph
from loop_graph_core.graph.dag import (
    DagError,
    DagNode,
    DagSpec,
    NodeRegistry,
    PredicateRegistry,
)
from loop_graph_core.graph.spec import NodeFn
from loop_graph_core.session import inspect_thread, project, run_thread

from ..common import APP_DIR, SubParsers, add_thread_arg, runtime

#: 示例规格目录（仓库内 `examples/full_demo/dags/`）。
DAGS_DIR = Path(__file__).resolve().parents[1] / "dags"
#: 两个示例：同一 registry、不同分流（CLI 可 validate / run）。
EXAMPLE_SPECS = ("happy_path.json", "fix_path.json")
#: 判定函数演示规格：用 `when` 转移（CLI 的 dag validate / run 已注入 demo predicates）。
PREDICATE_SPEC = "predicate_path.json"

#: `dag run` 的 state 归并：notes 追加、保留最后 10 条。
DAG_REDUCERS = {"notes": lambda old, new: [*old, *new][-10:]}
#: `dag run` 回显字段。
DAG_RESULT_FIELDS = ("thread_id", "phase", "events", "verdict", "report", "fixed")
#: `dag inspect` 投影字段。
DAG_INSPECT_FIELDS = ("thread_id", "phase", "verdict", "report", "fixed")
#: 步数预算（与 session 同口径）。
MAX_STEPS = 32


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


# --- 子命令 ------------------------------------------------------------------


def _cmd_validate(args: argparse.Namespace) -> int:
    """解析 + 校验 + 用 demo registry / predicates 试构图（未知类型或判定名也在这里暴露）。"""
    dag = load_dag(args.spec)
    build_dag_graph(dag, demo_registry(), predicates=demo_predicates())
    emit_json(
        {
            "valid": True,
            "entry": dag.entry,
            "nodes": [node.id for node in dag.nodes.values()],
            "edges": len(dag.edges),
            "transitions": len(dag.transitions),
        }
    )
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    """把 DAG 编译成 GraphSpec 后走会话层执行：线程目录落盘，可 inspect。"""
    dag = load_dag(args.spec)
    spec = build_dag_graph(dag, demo_registry(), predicates=demo_predicates())
    rt = runtime(args)
    initial: dict[str, Any] = {
        "thread_id": args.thread_id,
        "dag": dag.to_dict(),
        "items": [],
        "notes": [],
    }
    final = run_thread(
        spec,
        initial,
        home=rt.home,
        thread_id=args.thread_id,
        clock=rt.clock,
        max_steps=MAX_STEPS,
        engine=args.engine,
        reducers=DAG_REDUCERS,
        app_dir=APP_DIR,
    )
    emit_json(project(final, DAG_RESULT_FIELDS))
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    """查看 dag 线程：投影字段 + 可选快照历史。"""
    emit_json(
        inspect_thread(
            args.home,
            args.thread_id,
            app_dir=APP_DIR,
            fields=DAG_INSPECT_FIELDS,
            history=args.history,
        )
    )
    return 0


def register(subparsers: SubParsers) -> None:
    group = subparsers.add_parser("dag", help="per-task DAG：校验 / 运行 / 查看 JSON 规格")
    sub = group.add_subparsers(dest="dag_command", required=True)

    validate = sub.add_parser("validate", help="校验 DAG JSON 规格（含 demo registry 类型检查）")
    validate.add_argument("--spec", type=Path, required=True, help="DAG JSON 文件")
    validate.set_defaults(func=_cmd_validate)

    run_p = sub.add_parser("run", help="运行 DAG（线程落盘，可 inspect）")
    run_p.add_argument("--spec", type=Path, required=True, help="DAG JSON 文件")
    add_thread_arg(run_p, positional=False, required=True)
    # 子命令级 --home：支持 `dag run ... --home DIR`（缺省沿用全局 --home）。
    run_p.add_argument("--home", type=Path, default=argparse.SUPPRESS, help="线程根目录（也可放在 dag 之前）")
    run_p.set_defaults(func=_cmd_run, needs_home=True)

    inspect_p = sub.add_parser("inspect", help="查看 DAG 线程 state / 快照历史")
    add_thread_arg(inspect_p)
    inspect_p.add_argument("--history", action="store_true")
    inspect_p.set_defaults(func=_cmd_inspect, needs_home=True)
