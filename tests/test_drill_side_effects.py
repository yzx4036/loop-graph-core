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
        check=False,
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


def _run_main_with_record(module: ModuleType, tmp_path: Path) -> tuple[int, dict[str, Any]]:
    record = tmp_path / "drill.json"
    code = module.main(["--record", str(record)])
    return code, json.loads(record.read_text(encoding="utf-8"))


def _by_case(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {case["case"]: case for case in payload["cases"]}


def test_unchanged_failure_only_breaks_atomic_case(tmp_path, monkeypatch):
    """注入 t-1 的 load_state 漂移：只有 atomic 窗口用例失败（unchanged=False）。"""
    module = _load_script()
    original = module.load_state
    calls = {"n": 0}

    def drifting_load_state(directory: Path) -> dict[str, Any]:
        state = original(directory)
        if Path(directory).name == "t-1":
            calls["n"] += 1
            if calls["n"] >= 2:
                return {**state, "step": 999}
        return state

    monkeypatch.setattr(module, "load_state", drifting_load_state)
    code, payload = _run_main_with_record(module, tmp_path)
    cases = _by_case(payload)
    assert code != 0
    assert payload["all_ok"] is False
    atomic = cases["atomic_state_write_crash_window"]
    assert atomic["ok"] is False
    assert atomic["unchanged"] is False
    assert all(case["ok"] is True for name, case in cases.items() if name != "atomic_state_write_crash_window")


def test_deduped_failure_only_breaks_idempotent_case(tmp_path, monkeypatch):
    """注入去重失效：只有幂等重放用例失败（deduped=False）。"""
    module = _load_script()

    def no_dedupe(key: str, applied_keys: set[str], side_effect_log: list[str]) -> bool:
        side_effect_log.append(key)
        return True

    monkeypatch.setattr(module, "_apply_idempotent", no_dedupe)
    code, payload = _run_main_with_record(module, tmp_path)
    cases = _by_case(payload)
    assert code != 0
    assert payload["all_ok"] is False
    replay = cases["idempotent_node_replay"]
    assert replay["ok"] is False
    assert replay["deduped"] is False
    assert replay["side_effect_count"] == 3
    assert all(case["ok"] is True for name, case in cases.items() if name != "idempotent_node_replay")


def test_corrupt_non_store_error_only_breaks_corrupt_case(tmp_path, monkeypatch):
    """注入损坏数据路径的非 StoreError 异常：只有 corrupt 用例失败并记录异常类型。"""
    module = _load_script()
    original = module.load_state

    def raising_load_state(directory: Path) -> dict[str, Any]:
        if Path(directory).name == "t-4":
            raise RuntimeError("injected boom")
        return original(directory)

    monkeypatch.setattr(module, "load_state", raising_load_state)
    code, payload = _run_main_with_record(module, tmp_path)
    cases = _by_case(payload)
    assert code != 0
    assert payload["all_ok"] is False
    corrupt = cases["corrupt_state_rejected"]
    assert corrupt["ok"] is False
    assert "RuntimeError" in corrupt["error"]
    assert corrupt["file_content_preserved"] is True
    assert all(case["ok"] is True for name, case in cases.items() if name != "corrupt_state_rejected")
