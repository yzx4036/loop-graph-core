"""框架自身的确定性守卫与测试基座自检。"""

from __future__ import annotations

from pathlib import Path

import pytest

from loop_graph_core.testing import (
    FakeInteraction,
    find_nondeterminism_violations,
    scan_nondeterminism,
)

SRC = Path(__file__).resolve().parents[1] / "src"
PKG = SRC / "loop_graph_core"
#: clock 是唯一真实时钟来源；llm 的退避抖动是有意的随机（只影响等待时长）。
EXEMPT = {PKG / "clock.py", PKG / "llm.py"}


def test_framework_src_is_deterministic():
    assert scan_nondeterminism(SRC, exempt=EXEMPT) == []


@pytest.mark.parametrize(
    "snippet",
    [
        "import random as r\nr.random()",
        "import random\nrandom.randrange(3)",
        "from random import choice\nchoice([1, 2])",
        "import datetime as dt\ndt.datetime.now()",
        "from datetime import datetime\ndatetime.today()",
        "import time\ntime.time()",
        "from time import time as t\nt()",
        "import secrets\nsecrets.token_hex()",
        "from uuid import uuid4\nuuid4()",
    ],
)
def test_detector_catches_bypasses(snippet):
    assert find_nondeterminism_violations(snippet), f"未检出：{snippet!r}"


@pytest.mark.parametrize(
    "snippet",
    [
        "import random\nrng = random.Random(42)\nrng.choice([1, 2])",
        "from random import Random\nrng = Random(42)\nrng.shuffle([])",
        "import time\ntime.monotonic()",
        "import datetime\ndatetime.datetime(2026, 1, 1)",
        "from datetime import timezone\nprint(timezone.utc)",
    ],
)
def test_detector_allows_deterministic_uses(snippet):
    assert find_nondeterminism_violations(snippet) == []


def test_scan_reports_planted_violation(tmp_path):
    (tmp_path / "bad.py").write_text("import time\ntime.time()\n", encoding="utf-8")
    (tmp_path / "ok.py").write_text("import time\ntime.monotonic()\n", encoding="utf-8")
    assert scan_nondeterminism(tmp_path) == ["bad.py: time.time"]
    assert scan_nondeterminism(tmp_path, exempt=[tmp_path / "bad.py"]) == []


def test_fake_interaction():
    fake = FakeInteraction(interactive=True, answers=["yes"])
    assert fake.is_interactive() is True
    assert fake.ask("继续？") == "yes"
    fake.notice("提示")
    assert fake.prompts == ["继续？"]
    assert fake.notices == ["提示"]
    with pytest.raises(AssertionError):
        fake.ask("还有吗？")
