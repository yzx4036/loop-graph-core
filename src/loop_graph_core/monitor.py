"""采样与监控会话原语：多次快照、前后 diff 与阈值判定（迭代 10 / #12）。

长驻会话（性能 / 内存 / 自定义指标监控）的通用骨架，具体 profiler 留在下游：

- 采样器由调用方注入（`Callable[[], Mapping[str, float]]`），框架不实现
  Unity Profiler / tracemalloc 之类的采集端；
- 时间与睡眠全部注入：时间戳与时长上限走 `Clock`，采样间隔走 `sleeper`
  （缺省 `time.sleep`），测试零真实等待、时间可复现；
- `max_samples` / `max_duration_s` 到达后**正常收尾**（不抛异常），返回已采快照；
- `snapshot_dir` 给定时每次采样原子落盘 `NNN.json`（index 零填充、可读回），
  便于接到 `artifacts.py` 的归档链路；
- `judge` 把一串快照按 `ThresholdRule` 判成结构化 `Verdict`（`leak` + 逐条原因，
  原因文本含 metric 名与实际读数）；
- 采样器异常 / 返回非法读数 → `SamplingError`（带 index 与 metric 上下文，不吞异常）。
"""

from __future__ import annotations

import itertools
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .clock import Clock, SystemClock
from .errors import ExecutionFailure
from .store import save_json_atomic

#: 快照文件名模板：三位零填充序号（超过 999 自然扩位）+ `.json`。
SNAPSHOT_NAME_TEMPLATE = "{index:03d}.json"

#: 异常消息里原始读数的最大展示长度：超长截断，防止异常路径二次爆炸。
_REPR_LIMIT = 120


def _require_count(name: str, value: object) -> None:
    """计数字段必须是真正的非负整数：bool 是 int 子类，但语义上不算计数。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} 必须是非负整数：{value!r}")
    if value < 0:
        raise ValueError(f"{name} 不能为负：{value!r}")


def _safe_repr(value: object) -> str:
    """异常路径专用的安全 repr：格式化失败退回类型名，超长截断。

    Python 3.11+ 对超大整数转字符串有位数上限（默认 4300 位），
    直接 `{value!r}` 会让「包装原始异常」的代码自己抛 `ValueError`。
    """
    try:
        text = repr(value)
    except Exception:  # noqa: BLE001 - 任意对象的 __repr__ 都可能失败，异常路径不能再抛
        return f"<{type(value).__name__}>"
    if len(text) <= _REPR_LIMIT:
        return text
    return f"{text[:_REPR_LIMIT]}…（共 {len(text)} 字符）"


class SamplingError(RuntimeError, ExecutionFailure):
    """采样失败：`index` 是失败的采样序号，`metric` 是能定位到的指标名（如可得）。"""

    def __init__(self, message: str, *, index: int, metric: str | None = None) -> None:
        super().__init__(message)
        self.index = index
        self.metric = metric


@dataclass(frozen=True)
class SamplingConfig:
    """采样配置：间隔、上限与落盘目录。"""

    interval_s: float = 1.0
    max_samples: int = 60
    max_duration_s: float | None = None
    snapshot_dir: str | Path | None = None

    def __post_init__(self) -> None:
        if not math.isfinite(self.interval_s):
            raise ValueError(f"interval_s 必须是有限数值：{self.interval_s!r}")
        if self.interval_s < 0:
            raise ValueError(f"interval_s 不能为负：{self.interval_s!r}")
        if self.max_duration_s is not None:
            if not math.isfinite(self.max_duration_s):
                raise ValueError(f"max_duration_s 必须是有限数值：{self.max_duration_s!r}")
            if self.max_duration_s < 0:
                raise ValueError(f"max_duration_s 不能为负：{self.max_duration_s!r}")
        _require_count("max_samples", self.max_samples)


@dataclass(frozen=True)
class Snapshot:
    """单次采样：序号、Clock 时间戳（ISO）与指标读数。

    `metrics` 在构造时拷入并冻结为只读映射：调用方事后修改自己的 dict 不影响快照。
    """

    index: int
    at: str
    metrics: Mapping[str, float]

    def __post_init__(self) -> None:
        object.__setattr__(self, "metrics", MappingProxyType(dict(self.metrics)))

    def to_dict(self) -> dict[str, Any]:
        """JSON 友好的普通结构（`metrics` 还原为 dict）。"""
        return {"index": self.index, "at": self.at, "metrics": dict(self.metrics)}


@dataclass(frozen=True)
class MetricDelta:
    """单个指标的前后差值：`delta = after - before`。"""

    metric: str
    before: float
    after: float
    delta: float

    def to_dict(self) -> dict[str, Any]:
        """JSON 友好的普通结构。"""
        return {"metric": self.metric, "before": self.before, "after": self.after, "delta": self.delta}


@dataclass(frozen=True)
class Verdict:
    """判定结果：`leak` 是否泄漏，`reasons` 逐条原因（空 = 正常）。"""

    leak: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        """JSON 友好的普通结构（`reasons` 转 list）。"""
        return {"leak": self.leak, "reasons": list(self.reasons)}


class SamplingSession:
    """一次采样会话：`start` → 若干次 `sample` → `stop`。

    生命周期：`start` 幂等（首次调用记录起点时刻）；`stop` 幂等（返回全部快照），
    停止后不能再采样。`run` = `start` + 按 `interval_s` 循环采样 + `stop`，
    到达 `max_samples` / `max_duration_s` 时正常收尾，不抛异常。
    """

    def __init__(
        self,
        sampler: Callable[[], Mapping[str, float]],
        *,
        config: SamplingConfig = SamplingConfig(),
        clock: Clock | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        if not callable(sampler):
            raise TypeError(f"sampler 必须可调用：{sampler!r}")
        self._sampler = sampler
        self._config = config
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._sleeper: Callable[[float], None] = sleeper if sleeper is not None else time.sleep
        self._snapshots: list[Snapshot] = []
        self._started = False
        self._stopped = False
        self._start_at: datetime | None = None

    @property
    def snapshots(self) -> tuple[Snapshot, ...]:
        """已采集的快照（只读视图，按采样顺序）。"""
        return tuple(self._snapshots)

    def start(self) -> None:
        """标记会话开始并记录起点时刻；重复调用无副作用（停止后也不会重启）。"""
        if self._started:
            return
        self._started = True
        self._start_at = self._clock.now()

    def sample(self) -> Snapshot:
        """采一次样（不睡眠）：记录快照、（可配）落盘并返回。

        采样器异常或读数非法（非数值 / 非有限值）→ `SamplingError`，带 index 与
        metric 上下文；落盘失败是存储错误（`StoreError`），快照不记录。
        """
        if not self._started:
            raise RuntimeError("会话尚未 start()：先 start() 再 sample()")
        if self._stopped:
            raise RuntimeError("会话已 stop()：不能再采样")
        index = len(self._snapshots)
        try:
            raw = self._sampler()
        except Exception as exc:
            raise SamplingError(f"采样器失败（index={index}）：{exc}", index=index) from exc
        if not isinstance(raw, Mapping):
            raise SamplingError(
                f"采样器必须返回指标映射（index={index}），实际得到 {type(raw).__name__}",
                index=index,
            )
        metrics: dict[str, float] = {}
        for metric, reading in raw.items():
            try:
                value = float(reading)
            except (TypeError, ValueError, OverflowError) as exc:
                raise SamplingError(
                    f"指标 {metric!r} 的读数不是数值（index={index}）：{_safe_repr(reading)}",
                    index=index,
                    metric=metric,
                ) from exc
            if not math.isfinite(value):
                # NaN 与任何阈值比较都为 False，放行等于静默跳过判定，因此直接拒绝。
                raise SamplingError(
                    f"指标 {metric!r} 的读数不是有限数值（index={index}）：{_safe_repr(reading)}",
                    index=index,
                    metric=metric,
                )
            metrics[metric] = value
        snapshot = Snapshot(index=index, at=self._clock.now().isoformat(), metrics=metrics)
        if self._config.snapshot_dir is not None:
            save_json_atomic(
                Path(self._config.snapshot_dir),
                SNAPSHOT_NAME_TEMPLATE.format(index=index),
                snapshot.to_dict(),
            )
        self._snapshots.append(snapshot)
        return snapshot

    def run(self) -> list[Snapshot]:
        """`start` + 循环采样：间隔用 `sleeper`，上限到达即正常收尾并返回全部快照。"""
        self.start()
        while not self._stopped and not self._limits_reached():
            if self._snapshots:
                self._sleeper(self._config.interval_s)
                # sleeper 可能回调 stop()，Clock 也可能已推进过时长上限：睡后复检。
                if self._stopped or self._limits_reached():
                    break
            self.sample()
        return self.stop()

    def stop(self) -> list[Snapshot]:
        """结束会话并返回全部快照；幂等，停止后不能再采样。"""
        self._stopped = True
        return list(self._snapshots)

    def _limits_reached(self) -> bool:
        """是否已到采样数或时长上限（时长按注入 Clock 的流逝计算）。"""
        if len(self._snapshots) >= self._config.max_samples:
            return True
        limit = self._config.max_duration_s
        if limit is None or self._start_at is None:
            return False
        return (self._clock.now() - self._start_at).total_seconds() >= limit


def diff_snapshots(before: Snapshot, after: Snapshot) -> list[MetricDelta]:
    """两次快照的逐指标差值（`after - before`），按指标名排序。

    只比较两侧都出现的指标：新出现 / 消失的指标没有可比基线，不产生 delta
    （需要时直接看两侧 `metrics`）。读数未变的指标也保留（delta=0）。
    """
    common = sorted(set(before.metrics) & set(after.metrics))
    return [
        MetricDelta(
            metric=name,
            before=before.metrics[name],
            after=after.metrics[name],
            delta=after.metrics[name] - before.metrics[name],
        )
        for name in common
    ]


@dataclass(frozen=True)
class ThresholdRule:
    """单个指标的判定规则；全部留空 = 该指标恒判正常。

    - `max_value`：绝对值上限（读数严格大于才判）；
    - `max_growth`：相邻两次采样的最大增长（严格大于才判）；
    - `monotonic_growth`：连续增长 N 次判泄漏（0 = 不判；严格递增计一次，
      中间出现下降即清零）。
    """

    max_value: float | None = None
    max_growth: float | None = None
    monotonic_growth: int = 0

    def __post_init__(self) -> None:
        for name in ("max_value", "max_growth"):
            value = getattr(self, name)
            if value is not None and not math.isfinite(value):
                raise ValueError(f"{name} 必须是有限数值：{value!r}")
        _require_count("monotonic_growth", self.monotonic_growth)


def judge(snapshots: Sequence[Snapshot], rules: Mapping[str, ThresholdRule]) -> Verdict:
    """按规则判定一串快照是否泄漏：返回结构化 `Verdict`。

    - `snapshots` 按采样顺序传入；同一指标只在它出现的快照之间比较；
    - 缺测快照保留在序列里（读数为 None）：`max_growth` 只比较原始序列中
      **相邻且双方都有该指标**的快照，缺测会中断 `monotonic_growth` 的连续计数
      （与 `diff_snapshots` 的双侧可比口径一致）；
    - 边界是严格大于：读数恰好等于阈值不判，越过才判；
    - 每条「指标 × 规则」最多给一条原因（首次越界处），原因含 metric 名与实际读数；
    - 规则里的指标从未出现在快照中 → 无从判定，不产生原因；
    - `leak = 存在至少一条原因`。
    """
    reasons: list[str] = []
    for metric in sorted(rules):
        rule = rules[metric]
        series: list[tuple[int, float | None]] = [
            (snapshot.index, snapshot.metrics.get(metric)) for snapshot in snapshots
        ]
        if rule.max_value is not None:
            for index, value in series:
                if value is not None and value > rule.max_value:
                    reasons.append(f"指标 {metric!r} 超过上限 {rule.max_value:g}：第 {index} 次采样读数 {value:g}")
                    break
        if rule.max_growth is not None:
            for (prev_index, prev), (index, value) in itertools.pairwise(series):
                if prev is None or value is None:
                    continue
                if value - prev > rule.max_growth:
                    reasons.append(
                        f"指标 {metric!r} 相邻增长超过 {rule.max_growth:g}："
                        f"第 {prev_index}→{index} 次采样 {prev:g} → {value:g}"
                    )
                    break
        if rule.monotonic_growth > 0:
            streak = 0
            for (prev_index, prev), (index, value) in itertools.pairwise(series):
                if prev is None or value is None:
                    streak = 0  # 缺测按中断处理：不能把跨缺测的两段增长连成一段。
                elif value > prev:
                    streak += 1
                    if streak >= rule.monotonic_growth:
                        reasons.append(
                            f"指标 {metric!r} 连续增长 {streak} 次（阈值 {rule.monotonic_growth}）："
                            f"第 {prev_index}→{index} 次采样 {prev:g} → {value:g}"
                        )
                        break
                else:
                    streak = 0
    return Verdict(leak=bool(reasons), reasons=tuple(reasons))
