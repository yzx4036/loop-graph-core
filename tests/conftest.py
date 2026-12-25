"""测试全局配置：`required` 标记（审计 T05，#51）。

被标记的用例是「能力可用时必须真正执行」的关键用例：如果它被 skip、而对应能力在
环境里其实可用，整个会话判失败（防止 CI 静默少跑）。

    @pytest.mark.required("offline")     # 总是必须有（任何环境都要真跑）
    @pytest.mark.required("langgraph")   # 装了 langgraph 就必须有
    @pytest.mark.required("patch")       # 系统 patch 可执行文件可用时必须有
    @pytest.mark.required("cdp")         # websocket-client 可用时必须有

环境判断集中在 `_capability`，测试文件只声明「依赖哪种能力」，不写平台分支。
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _bootstrap_repo_paths() -> None:
    """把仓库 `src/` 与 `examples/` 加入 `sys.path`（幂等）。

    未执行 `pip install -e .` / `pip install -e examples/full_demo` 时，从仓库根
    直接跑 pytest 也能找到 `loop_graph_core` 与 `full_demo`；已安装环境保持兼容。
    `PYTHONPATH` 同步补齐，使继承 `os.environ` 的子进程测试同样可导入仓库代码。
    """
    entries: list[str] = []
    for relative in ("src", "examples"):
        candidate = _REPO_ROOT / relative
        if not candidate.is_dir():
            continue
        entry = str(candidate)
        entries.append(entry)
        if entry not in sys.path:
            sys.path.insert(0, entry)
    if entries:
        current = [part for part in os.environ.get("PYTHONPATH", "").split(os.pathsep) if part]
        missing = [entry for entry in entries if entry not in current]
        if missing:
            os.environ["PYTHONPATH"] = os.pathsep.join([*missing, *current])


_bootstrap_repo_paths()


#: 能力名 → 当前环境是否可用。
def _capability(name: str) -> bool:
    if name == "offline":
        return True
    if name == "langgraph":
        return importlib.util.find_spec("langgraph") is not None
    if name == "patch":
        return shutil.which("patch") is not None
    if name == "cdp":
        return importlib.util.find_spec("websocket") is not None
    raise ValueError(f"未知能力：{name!r}")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "required(env): 该用例在 env 能力可用时必须真正执行（被 skip 即会话失败）",
    )


#: 本会话里被 skip 的「必有」用例：nodeid → 能力名。
_SKIPPED_REQUIRED: dict[str, str] = {}


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    outcome = yield
    report = outcome.get_result()
    marker = item.get_closest_marker("required")
    if marker is not None and report.skipped:
        _SKIPPED_REQUIRED[item.nodeid] = str(marker.args[0]) if marker.args else "offline"


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    offenders = sorted(nodeid for nodeid, env in _SKIPPED_REQUIRED.items() if _capability(env))
    if not offenders:
        return
    for nodeid in offenders:
        print(f"REQUIRED-SKIPPED {nodeid}", file=sys.stderr)
    print(
        f"{len(offenders)} 个必跑用例被跳过（对应能力在环境里可用）：见上方 REQUIRED-SKIPPED 列表",
        file=sys.stderr,
    )
    session.exitstatus = pytest.ExitCode.TESTS_FAILED
