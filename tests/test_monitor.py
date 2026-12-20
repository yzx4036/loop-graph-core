"""采样监控原语：多次快照、上限收尾、落盘、diff 与阈值判定。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from loop_graph_core.monitor import (
    MetricDelta,
    SamplingConfig,
    SamplingError,
    SamplingSession,
    Snapshot,
    ThresholdRule,
    Verdict,
    diff_snapshots,
    judge,
)


class FakeClock:
    """可手动推进的注入时钟：时间只随 `advance` 走，测试零真实等待。"""

    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 1, 1, tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


def growth_sampler(step: float = 1.0):
    """单调增长 fake：每次采样 memory 增加 step。"""
    state = {"value": 0.0}

    def sampler() -> dict[str, float]:
        state["value"] += step
        return {"memory": state["value"]}

    return sampler


# --- 判定 -------------------------------------------------------------


def test_growth_fake_judged_as_leak():
    session = SamplingSession(
        growth_sampler(), config=SamplingConfig(max_samples=5), clock=FakeClock(), sleeper=lambda seconds: None
    )
    verdict = judge(session.run(), {"memory": ThresholdRule(monotonic_growth=3)})
    assert verdict.leak is True
    assert any("memory" in reason for reason in verdict.reasons)


def test_steady_fake_judged_as_normal():
    session = SamplingSession(
        lambda: {"memory": 10.0}, config=SamplingConfig(max_samples=5), clock=FakeClock(), sleeper=lambda seconds: None
    )
    verdict = judge(session.run(), {"memory": ThresholdRule(max_value=100, max_growth=1, monotonic_growth=2)})
    assert verdict == Verdict(leak=False, reasons=())


@pytest.mark.parametrize(("reading", "expected_leak"), [(10.0, False), (10.001, True)])
def test_max_value_boundary(reading, expected_leak):
    snaps = [Snapshot(index=0, at="t", metrics={"mem": reading})]
    assert judge(snaps, {"mem": ThresholdRule(max_value=10.0)}).leak is expected_leak


@pytest.mark.parametrize(("after", "expected_leak"), [(11.0, False), (11.001, True)])
def test_max_growth_boundary(after, expected_leak):
    snaps = [Snapshot(index=0, at="t0", metrics={"mem": 10.0}), Snapshot(index=1, at="t1", metrics={"mem": after})]
    assert judge(snaps, {"mem": ThresholdRule(max_growth=1.0)}).leak is expected_leak


def test_monotonic_growth_boundary():
    values = [1.0, 2.0, 3.0]  # 连续增长 2 次
    snaps = [Snapshot(index=i, at="t", metrics={"mem": v}) for i, v in enumerate(values)]
    assert judge(snaps, {"mem": ThresholdRule(monotonic_growth=3)}).leak is False
    assert judge(snaps, {"mem": ThresholdRule(monotonic_growth=2)}).leak is True


def test_monotonic_streak_resets_on_drop():
    values = [1.0, 2.0, 0.5, 1.0]  # 最长连续增长 1 次
    snaps = [Snapshot(index=i, at="t", metrics={"mem": v}) for i, v in enumerate(values)]
    assert judge(snaps, {"mem": ThresholdRule(monotonic_growth=2)}).leak is False


def test_judge_ignores_metrics_absent_from_snapshots():
    verdict = judge([Snapshot(index=0, at="t", metrics={"other": 1.0})], {"mem": ThresholdRule(max_value=0.0)})
    assert verdict == Verdict(leak=False, reasons=())
    assert judge([], {"mem": ThresholdRule(monotonic_growth=1)}) == Verdict(leak=False, reasons=())


def test_max_growth_does_not_bridge_missing_samples():
    gapped = [
        Snapshot(index=0, at="t0", metrics={"mem": 1.0}),
        Snapshot(index=1, at="t1", metrics={}),
        Snapshot(index=2, at="t2", metrics={"mem": 10.0}),
    ]
    # 跨缺测的 1 → 10 不是相邻采样：不按增长判；相邻时同样的跳变会判。
    assert judge(gapped, {"mem": ThresholdRule(max_growth=2.0)}).leak is False
    adjacent = [Snapshot(index=0, at="t0", metrics={"mem": 1.0}), Snapshot(index=1, at="t1", metrics={"mem": 10.0})]
    assert judge(adjacent, {"mem": ThresholdRule(max_growth=2.0)}).leak is True


def test_monotonic_streak_breaks_on_missing_samples():
    values = [1.0, 2.0, None, 3.0]
    snaps = [Snapshot(index=i, at="t", metrics={} if v is None else {"mem": v}) for i, v in enumerate(values)]
    # 过滤缺测后是 [1, 2, 3]，但缺测必须中断连续计数：最长连续增长只有 1 次。
    assert judge(snaps, {"mem": ThresholdRule(monotonic_growth=2)}).leak is False


def test_threshold_rule_rejects_negative_monotonic_growth():
    with pytest.raises(ValueError):
        ThresholdRule(monotonic_growth=-1)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("field", ["max_value", "max_growth"])
def test_threshold_rule_rejects_non_finite(field, value):
    with pytest.raises(ValueError):
        ThresholdRule(**{field: value})


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), True, 1.5])
def test_threshold_rule_rejects_non_integer_monotonic_growth(value):
    with pytest.raises(TypeError):
        ThresholdRule(monotonic_growth=value)


# --- 会话与上限 -------------------------------------------------------


def test_max_samples_finishes_normally():
    session = SamplingSession(lambda: {"x": 0.0}, config=SamplingConfig(max_samples=3), sleeper=lambda seconds: None)
    snaps = session.run()
    assert [snap.index for snap in snaps] == [0, 1, 2]
    assert session.snapshots == tuple(snaps)


def test_max_duration_finishes_normally():
    clock = FakeClock()
    sleeps: list[float] = []

    def sleeper(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)

    session = SamplingSession(
        lambda: {"x": 0.0},
        config=SamplingConfig(interval_s=1.0, max_samples=10, max_duration_s=2.5),
        clock=clock,
        sleeper=sleeper,
    )
    snaps = session.run()
    # t=0/1/2 采样，t=3 睡后发现到达上限：正常收尾而不是抛异常。
    assert len(snaps) == 3
    assert sleeps == [1.0, 1.0, 1.0]


def test_max_duration_zero_samples_nothing():
    session = SamplingSession(
        lambda: {"x": 0.0},
        config=SamplingConfig(max_duration_s=0.0),
        clock=FakeClock(),
        sleeper=lambda seconds: None,
    )
    assert session.run() == []


def test_clock_and_sleeper_injected():
    clock = FakeClock()
    sleeps: list[float] = []

    def sleeper(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)

    session = SamplingSession(
        lambda: {"x": 0.0},
        config=SamplingConfig(interval_s=0.5, max_samples=3),
        clock=clock,
        sleeper=sleeper,
    )
    snaps = session.run()
    assert sleeps == [0.5, 0.5]  # 最后一次采样后不再睡眠
    assert [snap.at for snap in snaps] == [
        "2026-01-01T00:00:00+00:00",
        "2026-01-01T00:00:00.500000+00:00",
        "2026-01-01T00:00:01+00:00",
    ]


def test_run_continues_after_manual_sample():
    session = SamplingSession(lambda: {"x": 0.0}, config=SamplingConfig(max_samples=2), sleeper=lambda seconds: None)
    session.start()
    first = session.sample()
    snaps = session.run()
    assert snaps[0] == first
    assert [snap.index for snap in snaps] == [0, 1]


def test_stop_from_sleeper_ends_run():
    session = SamplingSession(
        lambda: {"x": 0.0}, config=SamplingConfig(max_samples=10), sleeper=lambda seconds: session.stop()
    )
    assert len(session.run()) == 1


def test_lifecycle_start_is_idempotent_and_stop_is_final():
    session = SamplingSession(lambda: {"x": 1.0})
    with pytest.raises(RuntimeError):
        session.sample()
    session.start()
    session.start()  # 幂等
    snap = session.sample()
    assert snap.index == 0
    assert session.stop() == [snap]
    assert session.stop() == [snap]  # 幂等
    with pytest.raises(RuntimeError):
        session.sample()


@pytest.mark.parametrize(
    "kwargs", [{"interval_s": -1}, {"max_samples": -1}, {"max_duration_s": -0.1}]
)
def test_config_rejects_negative_values(kwargs):
    with pytest.raises(ValueError):
        SamplingConfig(**kwargs)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("field", ["interval_s", "max_duration_s"])
def test_config_rejects_non_finite(field, value):
    with pytest.raises(ValueError):
        SamplingConfig(**{field: value})


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), True, 1.5])
def test_config_rejects_non_integer_max_samples(value):
    with pytest.raises(TypeError):
        SamplingConfig(max_samples=value)


# --- 落盘与 diff ------------------------------------------------------


def test_snapshot_files_are_written_and_readable(tmp_path):
    readings = iter(((1.0, 2.0), (3.0, 5.0)))

    def sampler() -> dict[str, float]:
        mem, objs = next(readings)
        return {"mem": mem, "objs": objs}

    session = SamplingSession(
        sampler,
        config=SamplingConfig(max_samples=2, snapshot_dir=tmp_path),
        clock=FakeClock(),
        sleeper=lambda seconds: None,
    )
    snaps = session.run()
    files = sorted(tmp_path.glob("*.json"))
    assert [path.name for path in files] == ["000.json", "001.json"]
    stored = [json.loads(path.read_text(encoding="utf-8")) for path in files]
    assert stored == [snap.to_dict() for snap in snaps]


def test_diff_snapshots_delta():
    before = Snapshot(index=0, at="t0", metrics={"mem": 1.0, "objs": 2.0})
    after = Snapshot(index=1, at="t1", metrics={"mem": 3.5, "objs": 2.0})
    assert diff_snapshots(before, after) == [
        MetricDelta(metric="mem", before=1.0, after=3.5, delta=2.5),
        MetricDelta(metric="objs", before=2.0, after=2.0, delta=0.0),
    ]


def test_diff_skips_one_sided_metrics():
    before = Snapshot(index=0, at="t0", metrics={"a": 1.0, "gone": 5.0})
    after = Snapshot(index=1, at="t1", metrics={"a": 4.0, "new": 2.0})
    assert [delta.metric for delta in diff_snapshots(before, after)] == ["a"]


# --- 错误上下文 -------------------------------------------------------


def test_sampler_exception_wrapped_with_index_context():
    def sampler():
        raise ValueError("boom")

    session = SamplingSession(sampler)
    session.start()
    with pytest.raises(SamplingError, match="boom") as info:
        session.sample()
    assert info.value.index == 0
    assert info.value.metric is None
    assert "index=0" in str(info.value)


def test_non_numeric_metric_wrapped_with_metric_context():
    session = SamplingSession(lambda: {"mem": "n/a"})  # type: ignore[dict-item]
    session.start()
    with pytest.raises(SamplingError) as info:
        session.sample()
    assert info.value.metric == "mem"
    assert "mem" in str(info.value)


def test_overflowing_reading_wrapped_as_sampling_error():
    session = SamplingSession(lambda: {"mem": 10**1000})
    session.start()
    with pytest.raises(SamplingError) as info:
        session.sample()
    assert info.value.index == 0
    assert info.value.metric == "mem"
    assert isinstance(info.value.__cause__, OverflowError)


def test_huge_integer_reading_keeps_sampling_error_context():
    # 10**5000 超过 Python 3.11 默认的 int→str 4300 位限制：异常消息不能直接格式化它。
    session = SamplingSession(lambda: {"mem": 10**5000})
    session.start()
    with pytest.raises(SamplingError) as info:
        session.sample()
    assert info.value.index == 0
    assert info.value.metric == "mem"
    assert isinstance(info.value.__cause__, OverflowError)
    assert "index=0" in str(info.value)


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_non_finite_metric_rejected(bad):
    session = SamplingSession(lambda: {"mem": bad})
    session.start()
    with pytest.raises(SamplingError) as info:
        session.sample()
    assert info.value.metric == "mem"


def test_non_mapping_sampler_result_rejected():
    session = SamplingSession(lambda: [1, 2])  # type: ignore[arg-type,return-value]
    session.start()
    with pytest.raises(SamplingError, match="映射"):
        session.sample()


# --- 数据结构 ---------------------------------------------------------


def test_snapshot_freezes_and_copies_metrics():
    source = {"a": 1.0}
    snap = Snapshot(index=0, at="t", metrics=source)
    source["a"] = 99.0
    assert snap.metrics["a"] == 1.0
    with pytest.raises(TypeError):
        snap.metrics["a"] = 2.0  # type: ignore[index]


def test_snapshot_dict_roundtrip():
    snap = Snapshot(index=1, at="t", metrics={"a": 1.5})
    assert Snapshot(**snap.to_dict()) == snap


def test_to_dict_shapes():
    snap = Snapshot(index=2, at="t", metrics={"a": 1.0})
    assert set(snap.to_dict()) == {"index", "at", "metrics"}
    delta = MetricDelta(metric="a", before=1.0, after=2.0, delta=1.0)
    assert set(delta.to_dict()) == {"metric", "before", "after", "delta"}
    assert Verdict(leak=True, reasons=("r",)).to_dict() == {"leak": True, "reasons": ["r"]}
