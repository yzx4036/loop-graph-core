"""故障演练脚本（#54）的真实不变量与退出码测试。"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "drill_side_effects.py"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("drill_side_effects", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_script(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


def test_drill_all_cases_ok_and_exit_zero():
    proc = _run_script()
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["all_ok"] is True
    assert [case["case"] for case in payload["cases"]] == [
        "atomic_state_write_crash_window",
        "node_side_effect_before_commit",
        "idempotent_node_replay",
        "corrupt_state_rejected",
        "unknown_future_version_rejected",
    ]
    assert all(case["ok"] is True for case in payload["cases"])
    corrupt = payload["cases"][3]
    assert corrupt["raised"] == "StoreError"
    assert corrupt["file_content_preserved"] is True
    future = payload["cases"][4]
    assert future["raised"] == "StoreError"
    assert future["file_content_preserved"] is True


def test_case_helpers_report_invariants():
    module = _load_script()
    cases = [
        module.case_atomic_state_write_crash_window(),
        module.case_side_effect_before_commit(),
        module.case_idempotent_replay(),
        module.case_corrupt_state_rejected(),
        module.case_unknown_future_version_rejected(),
    ]
    assert all(case["ok"] is True for case in cases)
    assert module.case_side_effect_before_commit()["side_effect_count"] == 1
    assert module.case_idempotent_replay()["deduped"] is True


def test_invariant_failure_marks_cases_and_exit_nonzero(tmp_path, monkeypatch):
    """注入不变量失败：ok=false 且 main 返回非 0（不再无条件报成功）。"""
    module = _load_script()

    def broken_load_state(_directory: Path) -> dict[str, Any]:
        return {"step": 1, "status": "committed", "tampered": True}

    monkeypatch.setattr(module, "load_state", broken_load_state)
    record = tmp_path / "drill.json"
    assert module.main(["--record", str(record)]) != 0
    payload = json.loads(record.read_text(encoding="utf-8"))
    assert payload["all_ok"] is False
    assert all(case["ok"] is False for case in payload["cases"])
