"""故障演练：持久化原子性 + 外部副作用语义（#54）。

stdlib only。模拟“副作用已发生但 state 未提交”“崩溃窗口”“幂等重放”“损坏数据拒绝”。
不触网、不改业务数据。

Usage:
  python scripts/drill_side_effects.py
  python scripts/drill_side_effects.py --record docs/design/19-side-effects-drill.json
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from loop_graph_core.store import (  # noqa: E402
    SCHEMA_VERSION,
    StoreError,
    load_state,
    save_state,
    thread_dir,
)


def _result(name: str, ok: bool, **data: Any) -> dict[str, Any]:
    return {"case": name, "ok": bool(ok), **data}


def case_atomic_state_write_crash_window() -> dict[str, Any]:
    """写入新 state 前崩溃：旧 state 保持完整（原子替换语义；概念模拟）。"""
    with tempfile.TemporaryDirectory() as td:
        d = thread_dir(Path(td), "t-1")
        committed = {"step": 1, "status": "committed"}
        save_state(d, committed)
        before = load_state(d)
        # 模拟：业务副作用后、state 提交前崩溃（不调用 save_state）
        try:
            raise RuntimeError("crash before commit")
        except RuntimeError:
            pass
        after = load_state(d)
        return _result(
            "atomic_state_write_crash_window",
            before == committed and after == before,
            before=before,
            after=after,
            unchanged=(before == after),
        )


def case_side_effect_before_commit() -> dict[str, Any]:
    """副作用发生但提交前异常：state 未前进，副作用已发生（至少一次风险；概念模拟）。"""
    side_effect_log: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        d = thread_dir(Path(td), "t-2")
        initial = {"step": 0, "applied": []}
        save_state(d, initial)

        def node_with_side_effect(state: dict[str, Any]) -> dict[str, Any]:
            side_effect_log.append("charge:order-1")  # 外部副作用（模拟）
            raise RuntimeError("crash before state commit")

        try:
            node_with_side_effect(load_state(d))
        except RuntimeError:
            pass
        state = load_state(d)
        state_advanced = state.get("step") != 0
        ok = len(side_effect_log) == 1 and not state_advanced and state == initial
        return _result(
            "node_side_effect_before_commit",
            ok,
            side_effect_count=len(side_effect_log),
            state=state,
            state_advanced=state_advanced,
            risk="at-least-once if retried without idempotency key",
        )


def _apply_idempotent(key: str, applied_keys: set[str], side_effect_log: list[str]) -> bool:
    """幂等键去重：已应用过的 key 不再触发副作用（同进程内存，概念模拟）。"""
    if key in applied_keys:
        return False
    side_effect_log.append(key)
    applied_keys.add(key)
    return True


def case_idempotent_replay() -> dict[str, Any]:
    """幂等键去重：重放不重复副作用（同进程内存去重，概念模拟）。"""
    side_effect_log: list[str] = []
    applied_keys: set[str] = set()

    with tempfile.TemporaryDirectory() as td:
        d = thread_dir(Path(td), "t-3")
        save_state(d, {"step": 0, "applied_keys": []})
        for _attempt in range(3):  # 模拟恢复重放
            state = load_state(d)
            key = "charge:order-1"
            did = _apply_idempotent(key, applied_keys, side_effect_log)
            if did or key in state.get("applied_keys", []):
                save_state(d, {"step": 1, "applied_keys": sorted(applied_keys)})
        state = load_state(d)
        deduped = len(side_effect_log) == 1
        ok = (
            deduped
            and state.get("step") == 1
            and state.get("applied_keys") == sorted(applied_keys) == ["charge:order-1"]
        )
        return _result(
            "idempotent_node_replay",
            ok,
            attempts=3,
            side_effect_count=len(side_effect_log),
            side_effect_log=side_effect_log,
            state=state,
            deduped=deduped,
        )


def case_corrupt_state_rejected() -> dict[str, Any]:
    """损坏 JSON 被拒绝（只接受 StoreError），不静默清空，原文件字节保留。"""
    with tempfile.TemporaryDirectory() as td:
        d = thread_dir(Path(td), "t-4")
        d.mkdir(parents=True, exist_ok=True)
        p = d / "state.json"
        original = b"{broken"
        p.write_bytes(original)
        try:
            load_state(d)
        except StoreError as exc:
            exists = p.exists()
            preserved = exists and p.read_bytes() == original
            return _result(
                "corrupt_state_rejected",
                preserved,
                raised=type(exc).__name__,
                file_still_exists=exists,
                file_content_preserved=preserved,
            )
        except Exception as exc:  # noqa: BLE001 - 非预期异常必须判失败
            exists = p.exists()
            return _result(
                "corrupt_state_rejected",
                False,
                error=f"unexpected {type(exc).__name__}: {exc}",
                file_still_exists=exists,
                file_content_preserved=exists and p.read_bytes() == original,
            )
        exists = p.exists()
        return _result(
            "corrupt_state_rejected",
            False,
            error="load_state did not reject corrupt JSON",
            file_still_exists=exists,
            file_content_preserved=exists and p.read_bytes() == original,
        )


def case_unknown_future_version_rejected() -> dict[str, Any]:
    """未知未来高版本信封被真实 reader 拒绝（StoreError），不静默清空。"""
    with tempfile.TemporaryDirectory() as td:
        d = thread_dir(Path(td), "t-5")
        d.mkdir(parents=True, exist_ok=True)
        p = d / "state.json"
        payload = {"schema_version": 999, "kind": "state", "payload": {"step": 1}}
        text = json.dumps(payload, ensure_ascii=False)
        original = text.encode("utf-8")
        p.write_bytes(original)
        try:
            load_state(d)
        except StoreError as exc:
            exists = p.exists()
            preserved = exists and p.read_bytes() == original
            return _result(
                "unknown_future_version_rejected",
                preserved,
                schema_version=payload["schema_version"],
                supported=[SCHEMA_VERSION],
                rejected=True,
                raised=type(exc).__name__,
                file_still_exists=exists,
                file_content_preserved=preserved,
            )
        except Exception as exc:  # noqa: BLE001 - 非预期异常必须判失败
            exists = p.exists()
            return _result(
                "unknown_future_version_rejected",
                False,
                error=f"unexpected {type(exc).__name__}: {exc}",
                file_still_exists=exists,
                file_content_preserved=exists and p.read_bytes() == original,
            )
        exists = p.exists()
        return _result(
            "unknown_future_version_rejected",
            False,
            error="unknown schema_version should have raised StoreError",
            schema_version=payload["schema_version"],
            supported=[SCHEMA_VERSION],
            file_still_exists=exists,
            file_content_preserved=exists and p.read_bytes() == original,
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--record", default=None, help="write JSON readings to path")
    args = parser.parse_args(argv)

    cases = [
        case_atomic_state_write_crash_window(),
        case_side_effect_before_commit(),
        case_idempotent_replay(),
        case_corrupt_state_rejected(),
        case_unknown_future_version_rejected(),
    ]
    result = {
        "schema": 1,
        "issue": 54,
        "all_ok": all(c.get("ok") is True for c in cases),
        "cases": cases,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.record:
        out = Path(args.record)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"recorded: {out}")
    return 0 if result["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
