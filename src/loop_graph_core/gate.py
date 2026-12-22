"""entry / gate 节点与门禁产物。

- `entry_node`：四入口分流与前置校验，写 `entry.json`：

  | entry_mode | 条件 | 行为 |
  |---|---|---|
  | run | — | 进主链 |
  | approve | `status=awaiting_approval` | 回写 `gate.json.decision=approved` |
  | reject | `awaiting_approval` | 回写 `decision=rejected` + 理由，注入 `revision_source=gate` |
  | recover | 目标 phase ∈ 调用方白名单（None = 不限制） | 累加 recover 次数，回到该 phase |

  状态不符 / 非法 mode → `status=failed`，由路由直接 END。
- `gate_node`：人审门禁落盘（`gate.json`，decision=none）后立即 END，
  审批只发生在下一次进程。

提取自 game-design-workbench `graph/nodes/{entry,gate,common}.py`：
`NodeDeps` 换成本包 `Runtime`，`recoverable_phases` 改为入参，state 用通用 Mapping。
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any

from .clock import Clock
from .runtime import Runtime
from .store import (
    StoreError,
    load_failure,
    save_failure,
    save_json_atomic,
    staged_artifacts,
    thread_dir,
)

#: entry 产物文件名。
ENTRY_FILE = "entry.json"
#: 门禁产物文件名。
GATE_FILE = "gate.json"
#: 缺省门禁原因（下游可用 state["gate_reason"] 覆盖）。
DEFAULT_GATE_REASON = "prototype_package"
#: 合法入口模式。
ENTRY_MODES = ("run", "approve", "reject", "recover")


def write_json(path: Path, data: Any) -> None:
    """UTF-8 写 JSON（两空格缩进、中文不转义、末尾换行；自动建父目录）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def gate_payload(
    state: Mapping[str, Any],
    clock: Clock,
    *,
    decision: str,
    note: str = "",
) -> dict[str, Any]:
    """构造 `gate.json` 内容：`{reason, decision, note, evidence_gap, timestamp}`。

    gate 节点（首次落盘，decision=none）与 entry 节点（人审回写 approved/rejected）
    共用同一形状；时间一律来自注入时钟，保证确定性。
    """
    return {
        "reason": state.get("gate_reason") or DEFAULT_GATE_REASON,
        "decision": decision,
        "note": note,
        "evidence_gap": bool(state.get("evidence_gap", True)),
        "timestamp": clock.now().isoformat(),
    }


def _write_gate(
    directory: Path, runtime: Runtime, state: Mapping[str, Any], *, decision: str, note: str = ""
) -> None:
    """人审结论回写 `gate.json`（原子写；形状与 gate 节点一致）。"""
    save_json_atomic(directory, GATE_FILE, gate_payload(state, runtime.clock, decision=decision, note=note))


def _bump_recover_count(directory: Path, runtime: Runtime, state: Mapping[str, Any]) -> int:
    """recover 次数 +1 并返回新值。

    权威是失败 state 里的元数据（随 state 原子提交）；`failure.json` 只是诊断副本，
    尽力同步，写失败不影响恢复（C03）。
    """
    meta = state.get("failure")
    meta = dict(meta) if isinstance(meta, Mapping) else {}
    base = meta.get("recover_count")
    if not isinstance(base, int) or isinstance(base, bool):
        # 旧检查点没有 state 元数据：只能从诊断文件承接。
        try:
            failure = load_failure(directory)
        except StoreError:
            failure = None
        fallback = (failure or {}).get("recover_count", 0)
        base = fallback if isinstance(fallback, int) and not isinstance(fallback, bool) else 0
    count = base + 1

    try:
        record = dict(load_failure(directory) or {})
    except StoreError:
        record = {}
    if meta:
        # 诊断记录的核心字段必须与 state 元数据一致：不得把旧记录伪装成当前失败。
        same_failure = record.get("id") == meta.get("id")
        record.update(
            {
                "id": meta.get("id"),
                "phase": meta.get("phase", ""),
                "error": meta.get("error", ""),
                "recoverable": bool(meta.get("recoverable", True)),
                "recover_count": count,
            }
        )
        if not same_failure:
            record["traceback"] = ""
            record["dirty_artifacts"] = []
    else:
        record.update(
            {
                "recover_count": count,
                "recoverable": bool(record.get("recoverable", True)),
            }
        )
        record.setdefault("phase", "")
        record.setdefault("error", "")
    record["timestamp"] = runtime.clock.now().isoformat()
    record.setdefault("traceback", "")
    record.setdefault("dirty_artifacts", [])
    with contextlib.suppress(StoreError, OSError):
        save_failure(directory, record)
    return count


def entry_node(
    state: Mapping[str, Any],
    runtime: Runtime,
    *,
    recover_phase: str | None = None,
    recoverable_phases: Collection[str] | None = None,
) -> dict[str, Any]:
    """按 entry_mode 分流：落 `entry.json`，返回 status 与必要的审计字段。

    `recoverable_phases`：recover 可回到的 phase 白名单（下游定义）。缺省 `None` =
    不额外限制，与 `session.resume_thread` 的空白名单同口径（G06）；给定时对
    「重放目标」与失败现场记录的失败 phase（`state["failure"]["phase"]`）任一命中即放行
    （C04：会话层已授权的重放不因替换后的目标被拒）。
    `recover_phase`：引擎在调用 entry 前会把 `state.phase` 覆盖为 `"entry"`，
    因此 recover 的真实目标由调用方显式注入（参数或 `state["recover_phase"]`）；
    都不传时退化为读 `state.phase`。
    """
    directory = thread_dir(runtime.home, state["thread_id"], runtime.app_dir)
    mode = state.get("entry_mode", "run")
    status = state.get("status")
    reason: str | None = None
    update: dict[str, Any] = {}

    if mode == "run":
        new_status = "running"
    elif mode == "approve":
        if status != "awaiting_approval":
            reason = "approve 需要 status=awaiting_approval"
            new_status = "failed"
        else:
            _write_gate(directory, runtime, state, decision="approved")
            # 不改 status：路由仍要看到 awaiting_approval 才放行 finalize。
            new_status = status
            update["gate_decision"] = "approved"
    elif mode == "reject":
        if status != "awaiting_approval":
            reason = "reject 需要 status=awaiting_approval"
            new_status = "failed"
        else:
            note = str(state.get("gate_note") or "")
            _write_gate(directory, runtime, state, decision="rejected", note=note)
            new_status = status
            update["gate_decision"] = "rejected"
            update["revision_source"] = "gate"
    elif mode == "recover":
        # 引擎在调用 entry 前会把 state.phase 覆盖为 "entry"：真实目标优先用显式参数，
        # 其次用会话层注入的 state["recover_phase"]，最后才退回 state.phase。
        phase = recover_phase if recover_phase is not None else state.get("recover_phase") or state.get("phase")
        failure = state.get("failure")
        failure_phase = failure.get("phase") if isinstance(failure, Mapping) else None
        # 失败节点授权：重放目标或失败现场记录的失败 phase 任一命中即可（C04）。
        candidates = sorted({str(item) for item in (phase, failure_phase) if item})
        if status != "failed":
            reason = "recover 需要 status=failed"
            new_status = "failed"
        elif recoverable_phases is not None and not set(candidates) & set(recoverable_phases):
            reason = f"recover 目标 phase 不在白名单：{candidates}"
            new_status = "failed"
        else:
            count = _bump_recover_count(directory, runtime, state)
            new_status = "running"
            if isinstance(failure, Mapping):
                # 元数据随 state 走：诊断文件丢了也不丢授权与计数。
                update["failure"] = {**failure, "recover_count": count}
    else:
        reason = f"非法 entry_mode：{mode!r}（合法值 run/approve/reject/recover）"
        new_status = "failed"

    with staged_artifacts(directory, "entry") as staging:
        write_json(staging / ENTRY_FILE, {"entry_mode": mode, "status": new_status})
    if reason is not None:
        # 失败原因只写 stderr（经注入的交互适配器）：stdout 必须保持单个 JSON。
        runtime.interaction.notice(f"entry: {reason}")
    return {"status": new_status, **update}


def gate_node(state: Mapping[str, Any], runtime: Runtime) -> dict[str, Any]:
    """写 `gate.json`（decision=none）并置 `awaiting_approval`；返回后由静态边结束。"""
    directory = thread_dir(runtime.home, state["thread_id"], runtime.app_dir)
    reason = state.get("gate_reason") or DEFAULT_GATE_REASON
    save_json_atomic(directory, GATE_FILE, gate_payload(state, runtime.clock, decision="none"))
    return {"status": "awaiting_approval", "gate_reason": reason, "gate_decision": "none"}
