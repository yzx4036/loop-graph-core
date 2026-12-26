"""兼容性门禁自身的反例与自检（ADR 20，自 v0.7.0 起禁止破坏性升级）。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "check-compatibility.py"


def _load_gate():
    spec = importlib.util.spec_from_file_location("check_compatibility", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_baseline_v070_passes_current_api():
    gate = _load_gate()
    baseline = gate.json.loads(gate.DEFAULT_BASELINE.read_text(encoding="utf-8"))
    assert baseline["baseline_version"] == "0.7.0"
    assert gate.check(baseline, gate.collect_api()) == []


def test_breaking_changes_are_rejected():
    gate = _load_gate()
    module = "loop_graph_core.store"
    snap = gate.collect_api()
    fn = snap["modules"][module]["functions"]["save_state"]

    # 删除参数 / 改默认值 / 新增必填参数均视为破坏性。
    bad_removed = {"args": fn["args"][:1], "returns": fn["returns"]}
    assert gate.check({"modules": {module: {"functions": {"save_state": fn}}}},
                      {"modules": {module: {"functions": {"save_state": bad_removed}}}})

    changed_default = {"args": [dict(p) for p in fn["args"]], "returns": fn["returns"]}
    for p in changed_default["args"]:
        if p["default"] is not None:
            p["default"] = "42"
            break
    assert gate.check({"modules": {module: {"functions": {"save_state": fn}}}},
                      {"modules": {module: {"functions": {"save_state": changed_default}}}})

    added_required = {"args": [*fn["args"], {"name": "new_required", "kind": "pos", "default": None}],
                      "returns": fn["returns"]}
    assert gate.check({"modules": {module: {"functions": {"save_state": fn}}}},
                      {"modules": {module: {"functions": {"save_state": added_required}}}})

    # 追加可选参数是兼容的。
    added_optional = {"args": [*fn["args"], {"name": "new_optional", "kind": "kwonly", "default": "None"}],
                      "returns": fn["returns"]}
    assert gate.check({"modules": {module: {"functions": {"save_state": fn}}}},
                      {"modules": {module: {"functions": {"save_state": added_optional}}}}) == []


def test_deleted_export_or_constant_is_rejected():
    gate = _load_gate()
    base = {
        "modules": {
            "loop_graph_core": {"functions": {}, "classes": {}, "constants": ["SCHEMA_VERSION_X"], "all": ["__version__", "store"]},
        }
    }
    cur = {
        "modules": {
            "loop_graph_core": {"functions": {}, "classes": {}, "constants": [], "all": ["__version__"]},
        }
    }
    problems = gate.check(base, cur)
    assert any("__all__" in p for p in problems)
    assert any("SCHEMA_VERSION_X" in p for p in problems)
