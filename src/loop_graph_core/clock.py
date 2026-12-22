"""确定性基座：注入式时钟与单一 RNG 工厂（R-11、NFR1/NFR8）。

业务代码只能通过本模块取得时间与随机数：

- 时间：`Clock` 协议 + `SystemClock`（生产）/ `FixedClock`（测试、复现）；
- 随机：`seeded_rng(seed)` 是唯一 RNG 工厂（MT19937，`random.Random`）。

禁止在业务代码里直接调用系统时间、模块级随机函数、`secrets`、`uuid4`；
`tests/test_testing_kit.py` 的确定性守卫扫描 `src/` 强制该约束，本文件的 `SystemClock`
是唯一豁免点（它必须触碰真实时钟，否则生产环境没有时间来源）。
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol


class Clock(Protocol):
    """时钟协议：`now()` 必须返回带时区的 `datetime`。"""

    def now(self) -> datetime: ...


class SystemClock:
    """真实时钟：全仓唯一允许读取系统时间的地方。"""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


@dataclass(frozen=True)
class FixedClock:
    """固定时钟：测试与复现用，永远返回同一个时刻。"""

    instant: datetime

    def __post_init__(self) -> None:
        # 无时区的时间在跨时区换算时会静默出错，构造期直接拒绝。
        if self.instant.tzinfo is None:
            raise ValueError("FixedClock.instant 必须带时区（tz-aware datetime）")

    def now(self) -> datetime:
        return self.instant


def seeded_rng(seed: int) -> random.Random:
    """单一 RNG 工厂：同 seed 同序列（MT19937）。"""
    return random.Random(seed)
