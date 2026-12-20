"""monitor 子命令：用注入 fake clock/sleeper 演示采样、快照 diff 与阈值判定。"""

from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

from loop_graph_core.cli import emit_json, runtime_error
from loop_graph_core.monitor import (
    SamplingConfig,
    SamplingSession,
    Snapshot,
    ThresholdRule,
    diff_snapshots,
    judge,
)

from ..common import SubParsers


class _FakeClock:
    """仅由 fake sleeper 推进的时钟，监控演示不触发真实等待。"""

    def __init__(self) -> None:
        self.current = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def now(self) -> datetime:
        """返回当前确定性时间。"""
        return self.current

    def advance(self, seconds: float) -> None:
        """按采样间隔推进虚拟时间。"""
        self.current += timedelta(seconds=seconds)


def _parse_rule(value: str) -> tuple[str, str, float | int, ThresholdRule]:
    """解析 `metric:max_growth=N` / `max_value` / `monotonic_growth` 规则。"""
    try:
        metric, expression = value.split(":", 1)
        field, raw = expression.split("=", 1)
        if not metric or field not in {"max_growth", "max_value", "monotonic_growth"}:
            raise ValueError
        number = float(raw) if field != "monotonic_growth" else int(raw)
        rule = ThresholdRule(**{field: number})
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            "规则格式应为 metric:max_growth=N、metric:max_value=N 或 metric:monotonic_growth=N"
        ) from exc
    return metric, field, number, rule


def _load_snapshot(path: Path) -> Snapshot:
    """从快照 JSON 读回结构化 Snapshot，损坏数据转换成可读错误。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not {"index", "at", "metrics"} <= data.keys():
            raise ValueError("快照必须含 index、at、metrics 字段")
        if (
            isinstance(data["index"], bool)
            or not isinstance(data["index"], int)
            or data["index"] < 0
            or not isinstance(data["at"], str)
            or not data["at"]
        ):
            raise ValueError("快照 index 必须为非负整数，at 必须为非空字符串")
        raw_metrics = data["metrics"]
        if not isinstance(raw_metrics, dict):
            raise TypeError("快照 metrics 必须是对象")
        metrics: dict[str, float] = {}
        for name, value in raw_metrics.items():
            if (
                not isinstance(name, str)
                or isinstance(value, bool)
                or not isinstance(value, (int, float))
            ):
                raise TypeError(f"快照指标 {name!r} 必须是有限数值，实际为 {value!r}")
            try:
                number = float(value)
            except (OverflowError, ValueError) as exc:
                raise ValueError(f"快照指标 {name!r} 超出有限数值范围：{value!r}") from exc
            if not math.isfinite(number):
                raise ValueError(f"快照指标 {name!r} 必须是有限数值，实际为 {value!r}")
            metrics[name] = number
        return Snapshot(index=data["index"], at=data["at"], metrics=metrics)
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
        OverflowError,
    ) as exc:
        raise ValueError(f"无法读取快照 {path}：{exc}") from exc


def _cmd_run(args: argparse.Namespace) -> int:
    """运行固定模式采样，快照落盘并立即用默认阈值判定。"""
    if args.samples < 1:
        return runtime_error("--samples 必须是正整数")
    if not math.isfinite(args.interval) or args.interval < 0:
        return runtime_error("--interval 必须是有限的非负数")
    clock = _FakeClock()
    reading = {"value": 100.0}

    def sampler() -> dict[str, float]:
        if args.pattern == "growth":
            reading["value"] += 10.0
        return {"memory": reading["value"]}

    snapshot_dir = args.home / ".full-demo" / "monitor" / args.pattern
    session = SamplingSession(
        sampler,
        config=SamplingConfig(
            interval_s=args.interval,
            max_samples=args.samples,
            snapshot_dir=snapshot_dir,
        ),
        clock=clock,
        sleeper=clock.advance,
    )
    snapshots = session.run()
    verdict = judge(snapshots, {"memory": ThresholdRule(max_growth=5.0)})
    emit_json(
        {
            "pattern": args.pattern,
            "sample_count": len(snapshots),
            "snapshots": [snapshot.to_dict() for snapshot in snapshots],
            "snapshot_paths": [
                str(snapshot_dir / f"{snapshot.index:03d}.json") for snapshot in snapshots
            ],
            "verdict": verdict.to_dict(),
            "rule": {"memory": {"max_growth": 5.0}},
        }
    )
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    """读取两个快照并输出可比较指标的差值。"""
    try:
        before, after = (_load_snapshot(path) for path in args.snapshots)
        deltas = diff_snapshots(before, after)
    except ValueError as exc:
        return runtime_error(str(exc))
    emit_json(
        {
            "before": str(args.snapshots[0]),
            "after": str(args.snapshots[1]),
            "deltas": [delta.to_dict() for delta in deltas],
        }
    )
    return 0


def _cmd_judge(args: argparse.Namespace) -> int:
    """按命令行规则读取一个或多个快照并输出结构化 Verdict。"""
    try:
        metric, field, threshold, rule = _parse_rule(args.rule)
        snapshots = [_load_snapshot(path) for path in args.snapshots]
        verdict = judge(snapshots, {metric: rule})
    except ValueError as exc:
        return runtime_error(str(exc))
    emit_json(
        {
            "rule": {metric: {field: threshold}},
            "snapshot_count": len(snapshots),
            "verdict": verdict.to_dict(),
        }
    )
    return 0


def register(subparsers: SubParsers) -> None:
    """注册 monitor run、diff 与 judge 命令。"""
    group = subparsers.add_parser("monitor", help="采样监控（快照 / diff / 阈值；迭代 15 已实现）")
    sub = group.add_subparsers(dest="monitor_command", required=True)

    run = sub.add_parser("run", help="fake 采样、落盘并判定")
    run.add_argument("--pattern", choices=("growth", "stable"), required=True)
    run.add_argument("--samples", type=int, default=5)
    run.add_argument("--interval", type=float, default=1.0)
    run.set_defaults(func=_cmd_run, needs_home=True)

    diff = sub.add_parser("diff", help="比较两个落盘快照")
    diff.add_argument("snapshots", type=Path, nargs=2, metavar="SNAPSHOT")
    diff.set_defaults(func=_cmd_diff)

    judge_parser = sub.add_parser("judge", help="按规则判定落盘快照")
    judge_parser.add_argument("--rule", required=True, help="例如 memory:max_growth=5")
    judge_parser.add_argument("snapshots", type=Path, nargs="+")
    judge_parser.set_defaults(func=_cmd_judge)
