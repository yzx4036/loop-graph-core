"""线程会话：run / resume / inspect 的通用编排。

职责边界：

- **锁**：一次线程会话持线程锁（`store.thread_lock`），并发 run/resume 串行化；
- **执行**：编译并 invoke 图（引擎由 `graph.engine` 解析）；
- **失败快照**：运行期异常 → `state=failed` 落盘 + `failure.json`（含 phase / error /
  recoverable / recover_count / 脱敏 traceback / dirty_artifacts）；业务失败只落 state；
- **版本化**：每次成功（或业务失败）invoke 后追加一轮迭代快照；
- **人审**：approve / reject 只允许在 `awaiting_approval` 上；recover 只允许在
  `failed` 且 failure 可恢复、recover 次数未超限、目标 phase 在白名单内时。

提取自 game-design-workbench `cli.py` 的 `_invoke` / `_failure_record` / `_resume_locked`，
以及 bugfix-loop `runner.py` 的线程冲突拒绝与锁内复查；业务错误类型、phase 白名单、
结果字段都由下游注入。
"""

from __future__ import annotations

import contextlib
import json
import sys
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .clock import Clock
from .errors import StorageFailure
from .graph.compiled import CompiledGraph
from .graph.engine import compile_graph
from .graph.minigraph_engine import RecursionLimitError
from .graph.spec import GraphSpec
from .graph.state import StateValidationError
from .llm import NodeOutputError
from .observability import safe_count, span
from .redact import redact_secrets
from .store import (
    DEFAULT_APP_DIR,
    LOCK_FILE,
    STATE_FILE,
    LockTimeoutError,
    StateTooLargeError,
    StoreError,
    ThreadConflictError,
    current_snapshot,
    finish_pending,
    load_effective_state,
    load_failure,
    load_history,
    load_state,
    save_failure,
    save_snapshot,
    save_state,
    thread_dir,
    thread_lock,
)

#: 缺省的 result 投影字段（下游可传自己的字段表）。
RESULT_FIELDS: tuple[str, ...] = ("status", "thread_id", "phase")

#: 失败元数据在 state 里的键：恢复授权随失败 state 原子提交，failure.json 只是诊断。
FAILURE_KEY = "failure"

#: 同一失败谱系最多允许的 recover 次数（超过即拒绝，不许无限复活）。
MAX_RECOVER_COUNT = 2

#: 写进 failure.json 的 traceback 上限（字符）。
MAX_TRACEBACK = 4000


class SessionError(RuntimeError, StorageFailure):
    """会话层运行错误（线程不存在、状态不符、recover 被拒绝等）。"""


class ThreadNotFoundError(SessionError):
    """线程目录或 state.json 不存在。"""


class ThreadStateError(SessionError):
    """线程状态不满足本次操作的前置条件（如 resume 时不是 awaiting_approval）。"""


class RecoverRefusedError(ThreadStateError):
    """recover 被拒绝：失败不可恢复、次数超限或目标 phase 不在白名单。"""


@dataclass(frozen=True)
class FailureInfo:
    """异常分类结果：错误码 + 是否可恢复（写进 failure.json）。"""

    code: str
    recoverable: bool


#: 缺省分类规则（按顺序匹配，先到先得）；下游可用 `rules` 覆盖或追加。
DEFAULT_FAILURE_RULES: tuple[tuple[type[BaseException], str, bool], ...] = (
    (RecursionLimitError, "recursion_limit", False),
    (StateTooLargeError, "state_too_large", False),
    (StateValidationError, "schema_invalid", False),
    (NodeOutputError, "schema_invalid", False),
    (SessionError, "schema_invalid", False),
    (LockTimeoutError, "lock_timeout", True),
)


def classify_failure(
    exc: BaseException,
    *,
    rules: Collection[tuple[type[BaseException], str, bool]] | None = None,
) -> FailureInfo:
    """异常 → (错误码, 可恢复)：按规则表 isinstance 匹配，缺省 node_error/可恢复。"""
    for kind, code, recoverable in rules if rules is not None else DEFAULT_FAILURE_RULES:
        if isinstance(exc, kind):
            return FailureInfo(code=code, recoverable=recoverable)
    return FailureInfo(code="node_error", recoverable=True)


def redact_traceback(text: str, *, limit: int = MAX_TRACEBACK) -> str:
    """密钥脱敏并限长：failure.json 是可能被分享的诊断文件，不得泄漏凭据。"""
    return redact_secrets(text, limit=limit)


def _dirty_of(exc: BaseException) -> list[str]:
    """产物事务失败时的未提交清单；其他异常为空。"""
    dirty = getattr(exc, "dirty", None)
    return [str(item) for item in dirty] if isinstance(dirty, tuple) else []


def failure_meta(state: Mapping[str, Any]) -> dict[str, Any]:
    """state 里的失败元数据：`{id, phase, error, recoverable, recover_count}`。

    这是恢复授权的最小真源：与失败 state 一起原子提交（`invoke_thread`），
    `failure.json` 只是诊断副本。这是**宽松读取**（形状不对也返回空 dict），仅供
    引擎/记账路径使用；恢复入口必须用 `validate_failure_meta` 严格判定。
    """
    meta = state.get(FAILURE_KEY)
    return dict(meta) if isinstance(meta, Mapping) else {}


def validate_failure_meta(state: Mapping[str, Any]) -> dict[str, Any] | None:
    """严格读取失败元数据：`None` = 键不存在（旧检查点）。

    键存在但形状或类型无效时抛 `RecoverRefusedError`（fail closed）：不能把畸形
    元数据当成「没有元数据」去信任可能过期的 failure.json。
    """
    if FAILURE_KEY not in state:
        return None
    raw = state[FAILURE_KEY]
    if not isinstance(raw, Mapping):
        raise RecoverRefusedError(
            f"失败元数据无效：{FAILURE_KEY!r} 不是映射（{type(raw).__name__}）"
        )
    meta = dict(raw)
    checks = {
        "id": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "phase": lambda v: isinstance(v, str),
        "error": lambda v: isinstance(v, str),
        "recoverable": lambda v: isinstance(v, bool),
        # 负数会凭空多出恢复次数：拒绝（M5）。
        "recover_count": lambda v: isinstance(v, int) and not isinstance(v, bool) and v >= 0,
    }
    bad = sorted(key for key, check in checks.items() if not check(meta.get(key)))
    if bad:
        raise RecoverRefusedError(f"失败元数据无效：字段 {bad}（{meta!r}）")
    return meta


def _next_failure_id(state: Mapping[str, Any]) -> int:
    """失败 ID 单调递增（随 state 持久化），用于把诊断文件归属到具体一次失败。"""
    previous = failure_meta(state).get("id", 0)
    return previous + 1 if isinstance(previous, int) and not isinstance(previous, bool) else 1


def _previous_recover_count(directory: Path, phase: str, code: str) -> int:
    """旧检查点的回退：从 failure.json 承接同一失败谱系的 recover 次数。"""
    try:
        failure = load_failure(directory)
    except StoreError:
        return 0
    if not failure or failure.get("phase") != phase or failure.get("error") != code:
        return 0
    value = failure.get("recover_count", 0)
    return max(0, value) if isinstance(value, int) and not isinstance(value, bool) else 0


def _carried_recover_count(
    state: Mapping[str, Any], directory: Path, phase: str, code: str
) -> int:
    """同一失败谱系已用的 recover 次数：优先 state 元数据，旧检查点回退 failure.json。"""
    meta = failure_meta(state)
    if meta:
        if meta.get("phase") != phase or meta.get("error") != code:
            return 0
        count = meta.get("recover_count", 0)
        return max(0, count) if isinstance(count, int) and not isinstance(count, bool) else 0
    return _previous_recover_count(directory, phase, code)


def _new_failure_meta(
    state: Mapping[str, Any], directory: Path, phase: str, code: str
) -> dict[str, Any]:
    """本次失败的授权元数据：新 ID + 谱系内承接的 recover 次数。"""
    return {
        "id": _next_failure_id(state),
        "phase": phase,
        "error": code,
        "recover_count": _carried_recover_count(state, directory, phase, code),
    }


#: 诊断里异常消息摘要的上限（字符）：不落完整 prompt / 文件正文（S02）。
ERROR_SUMMARY_LIMIT = 200


def _safe_traceback(exc: BaseException) -> str:
    """诊断用异常摘要：类型 + 最内层位置 + 脱敏限长的消息（不落完整 traceback）。

    完整 traceback 会带上每个栈帧的源码行与完整异常消息（可能是整个 prompt 或文件
    正文，S02 的「禁止记录」档），因此只保留可定位的元数据与短摘要。
    """
    frames = 0
    where = "?"
    tb = exc.__traceback__
    while tb is not None:
        frames += 1
        where = f"{tb.tb_frame.f_code.co_filename}:{tb.tb_lineno}"
        tb = tb.tb_next
    message = redact_secrets(f"{type(exc).__name__}: {exc}", limit=ERROR_SUMMARY_LIMIT)
    return f"{message}\n（at {where}；{frames} 个栈帧已折叠，不落完整 traceback）"


def failure_record(
    directory: Path,
    exc: BaseException,
    phase: str,
    clock: Clock,
    *,
    rules: Collection[tuple[type[BaseException], str, bool]] | None = None,
    meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构造 failure.json：`{id, phase, error, recoverable, recover_count, traceback,
    dirty_artifacts[], timestamp}`。

    纯诊断（含与 state 元数据对齐的授权快照）：`id` / `recover_count` 取自
    `meta`（调用方已随失败 state 原子提交）；未给时按旧口径从 failure.json 承接。
    """
    info = classify_failure(exc, rules=rules)
    meta = meta or {}
    count = meta.get("recover_count")
    return {
        "id": meta.get("id"),
        "phase": phase,
        "error": info.code,
        "recoverable": bool(meta["recoverable"]) if "recoverable" in meta else info.recoverable,
        "recover_count": count
        if isinstance(count, int) and not isinstance(count, bool)
        else _previous_recover_count(directory, phase, info.code),
        "traceback": _safe_traceback(exc),
        "dirty_artifacts": _dirty_of(exc),
        "timestamp": clock.now().isoformat(),
    }


def save_failure_best_effort(directory: Path, failure: Mapping[str, Any]) -> None:
    """failure.json 只是诊断：写失败不掩盖原始错误（state 才是恢复依据）。"""
    try:
        save_failure(directory, failure)
    except (StoreError, OSError):
        pass


def failed_state(
    state: Mapping[str, Any],
    exc: BaseException,
    phase: str,
) -> dict[str, Any]:
    """失败检查点：优先用引擎附在异常上的最后合并 state（不丢已完成节点的进度）。"""
    latest = getattr(exc, "state", None)
    failed: dict[str, Any] = dict(latest) if isinstance(latest, Mapping) else dict(state)
    failed["status"] = "failed"
    failed["phase"] = phase
    return failed


def _phase_of(exc: BaseException, state: Mapping[str, Any]) -> str:
    latest = getattr(exc, "state", None)
    if isinstance(latest, Mapping) and latest.get("phase"):
        return str(latest["phase"])
    return str(state.get("phase") or "")


def persistable_state(state: Mapping[str, Any]) -> dict[str, Any]:
    """落盘视图：去掉 `_` 开头的私有键（`_llm` 等运行时依赖不持久化）。

    值必须可 JSON 序列化：不可序列化的字段立即抛 `SessionError`（指明键名），
    绝不把半截 state 写进 state.json / 快照。
    """
    clean: dict[str, Any] = {}
    for key, value in state.items():
        if str(key).startswith("_"):
            continue
        try:
            json.dumps(value)
        except (TypeError, ValueError) as exc:
            raise SessionError(f"state 字段不可 JSON 序列化：{key!r}（{exc}）") from exc
        clean[key] = value
    return clean


def invoke_thread(
    compiled: CompiledGraph,
    state: Mapping[str, Any],
    directory: Path,
    *,
    clock: Clock,
    business_errors: tuple[type[BaseException], ...] = (),
    failure_rules: Collection[tuple[type[BaseException], str, bool]] | None = None,
    snapshot_meta: Mapping[str, Any] | Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """执行一次 invoke 并落盘（调用方必须已持有线程锁）。

    - 成功：写 state，再追加一轮快照；**快照失败**时把线程标为 failed（`snapshot_error`、
      不可恢复），绝不留下「已跑完且可再次 resume」的旧状态（否则重试会重复执行业务节点）；
    - 业务失败（`business_errors`）：state=failed 落盘并登记快照，原样上抛（CLI 折算 exit 0）；
      登记快照失败不得吞掉原始业务异常；
    - 运行期失败：先落 state=failed（含失败 phase 与最后合并 state），并把恢复授权的最小
      元数据（`failure`：id / phase / error / recoverable / recover_count）随 state 原子提交；
      `failure.json` 只是诊断副本，尽力保存、写失败不影响恢复。
    """
    try:
        final = compiled.invoke(state)
        saved = persistable_state(final)
        save_state(directory, saved)
    except business_errors as exc:
        phase = _phase_of(exc, state)
        try:
            failed = persistable_state(failed_state(state, exc, phase))
            # 新失败绑定当前现场并 fail closed：不继承旧 failure 元数据（旧的
            # recoverable 授权不能用于这次业务失败），也不写 failure.json。
            failed[FAILURE_KEY] = {
                "id": _next_failure_id(failed),
                "phase": phase,
                "error": classify_failure(exc, rules=failure_rules).code,
                "recoverable": False,
                "recover_count": 0,
            }
            save_state(directory, failed)
        except (StoreError, OSError, SessionError):
            pass
        else:
            with contextlib.suppress(Exception):
                save_snapshot(directory, failed, clock=clock, meta=_meta(snapshot_meta, failed))
        raise
    except Exception as exc:
        phase = _phase_of(exc, state)
        info = classify_failure(exc, rules=failure_rules)
        try:
            failed = persistable_state(failed_state(state, exc, phase))
        except SessionError:
            failed = None
        # 谱系/id 以合并后的失败现场为准（entry 可能在本轮已回写计数）。
        failure = _new_failure_meta(failed or state, directory, phase, info.code)
        failure["recoverable"] = info.recoverable
        if failed is not None:
            failed[FAILURE_KEY] = failure
            try:
                # 恢复授权与失败 state 一起原子提交：诊断文件丢了也能 recover。
                save_state(directory, failed)
            except (StoreError, OSError, SessionError):
                pass
        save_failure_best_effort(
            directory,
            failure_record(directory, exc, phase, clock, rules=failure_rules, meta=failure),
        )
        raise

    try:
        save_snapshot(directory, saved, clock=clock, meta=_meta(snapshot_meta, saved))
    except Exception:
        _poison_after_snapshot_failure(directory, saved, clock=clock)
        raise
    return final


def _poison_after_snapshot_failure(
    directory: Path, saved: Mapping[str, Any], *, clock: Clock
) -> None:
    """收尾快照失败后的封条：保证旧成功状态不可再 resume。

    先尝试把 failed 标记写进 state（保留全部业务数据）；写不下去（接近大小上限 /
    磁盘错误）时退到 `failure.json` 的 `snapshot_error` 封条（`resume_thread` 会检查
    它并拒绝任何 decision）。两条路都失败则显式上抛，绝不静默留下可重入的成功状态。
    """
    failure = {
        "id": _next_failure_id(saved),
        "phase": str(saved.get("phase") or ""),
        "error": "snapshot_error",
        "recoverable": False,
        "recover_count": 0,
    }
    marked = dict(saved)
    marked["status"] = "failed"
    marked[FAILURE_KEY] = failure
    current = sys.exc_info()[1]
    record = {
        **failure,
        "traceback": _safe_traceback(current) if current is not None else "",
        "dirty_artifacts": [],
        "timestamp": clock.now().isoformat(),
    }
    try:
        save_state(directory, persistable_state(marked))
    except (StoreError, OSError, SessionError):
        # state 标记落不下去：用诊断文件封条兜底（resume_thread 对任何 decision 都会拒绝）。
        try:
            save_failure(directory, record)
        except (StoreError, OSError) as exc:
            raise SessionError(
                "收尾快照失败且失败标记无法持久化：线程不可再 resume（会重复执行业务节点），"
                "必须先人工处理"
            ) from exc
    else:
        save_failure_best_effort(directory, record)


def _meta(
    source: Mapping[str, Any] | Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None,
    state: Mapping[str, Any],
) -> Mapping[str, Any] | None:
    if callable(source):
        return source(state)
    return source


def _thread_exists(directory: Path) -> bool:
    return (directory / STATE_FILE).is_file()


def _refuse_if_poisoned(state: Mapping[str, Any], directory: Path, decision: str) -> None:
    """收尾快照失败后的封条：任何 decision 都拒绝（重入会重复执行业务节点）。

    优先看 state 元数据；state 标记没能落盘时，`failure.json` 里的 `snapshot_error`
    是最后的封条（`_poison_after_snapshot_failure` 的兜底通道）。
    """
    meta = failure_meta(state)
    if meta.get("error") == "snapshot_error":
        message = (
            f"线程处于「收尾快照失败」状态（failure id {meta.get('id')!r}）："
            "不允许 resume（会重复执行业务节点），先人工处理"
        )
    elif meta:
        return
    else:
        try:
            failure = load_failure(directory)
        except StoreError as exc:
            raise ThreadStateError(str(exc)) from exc
        if not failure or failure.get("error") != "snapshot_error":
            return
        message = (
            f"线程处于「收尾快照失败」状态（failure.json 封条 id {failure.get('id')!r}，"
            "state 标记未能落盘）：不允许 resume（会重复执行业务节点），先人工处理"
        )
    if decision == "recover":
        raise RecoverRefusedError(message)
    raise ThreadStateError(message)


def _replay_target(spec: GraphSpec, frontier: Any, source: Any = None) -> str | None:
    """失败超步的重放入口：能唯一确定 fan-out 源时返回它，否则 None。

    `source` 是失败现场记录的 `frontier_source`（产生该 frontier 的已执行节点）：
    优先在它里面找，避免多个 fan-out 拥有相同目标集合时反查到从未执行的节点。
    旧检查点没有该键，退回全图反查：结果唯一才允许自动恢复，歧义抛
    `RecoverRefusedError`（宁可拒绝，也不重放错的超步）。

    返回 None 表示无法整步重放：调用方退回「只补失败节点」。源节点会被再次执行，
    因此它必须可重入 / 幂等（并行重放的已知代价，见 02-graph §5.2）。
    """
    if not isinstance(frontier, (list, tuple)) or not frontier:
        return None
    wanted = set(frontier)
    recorded = isinstance(source, (list, tuple))
    pool = sorted(set(source)) if recorded else sorted(spec.parallel_edges)
    candidates = [
        name
        for name in pool
        if spec.parallel_edges.get(name) and set(spec.parallel_edges[name]) == wanted
    ]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise RecoverRefusedError(
            f"无法唯一确定失败超步的重放源：{candidates}（多个 fan-out 的目标集合相同）；"
            "请核对 state.json 的 frontier / frontier_source 后再决定 recover 目标"
        )
    return None


def run_thread(
    spec: GraphSpec,
    initial: Mapping[str, Any],
    *,
    home: Path,
    thread_id: str,
    clock: Clock,
    max_steps: int,
    engine: str | None = None,
    limits: Mapping[str, int] | None = None,
    enums: Mapping[str, tuple[str, ...]] | None = None,
    allowed_keys: frozenset[str] | set[str] | tuple[str, ...] | Mapping[str, Any] | None = None,
    reducers: Mapping[str, Callable[[Any, Any], Any]] | None = None,
    app_dir: str = DEFAULT_APP_DIR,
    auto_approve: bool = False,
    auto_approve_cap: int = 4,
    business_errors: tuple[type[BaseException], ...] = (),
    failure_rules: Collection[tuple[type[BaseException], str, bool]] | None = None,
    snapshot_meta: Mapping[str, Any] | Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """新开线程跑一次图；线程目录已存在且非空时拒绝（不返回旧结果）。

    `auto_approve=True` 时，落到 `awaiting_approval` 后自动以
    `entry_mode=approve` 再 invoke，最多 `auto_approve_cap` 轮（与 GDW 的 K+1 同思路）。
    """
    directory = thread_dir(home, thread_id, app_dir)
    compiled = compile_graph(
        spec,
        max_steps=max_steps,
        engine=engine,
        limits=limits,
        enums=enums,
        allowed_keys=allowed_keys,
        reducers=reducers,
    )
    with span("session.run_thread", engine=compiled.engine, auto_approve=auto_approve), thread_lock(
        directory
    ):
        if directory.exists() and any(entry.name != LOCK_FILE for entry in directory.iterdir()):
            raise ThreadConflictError(f"线程目录已存在且非空：{directory}（换新 thread_id 或 resume）")
        final = invoke_thread(
            compiled,
            initial,
            directory,
            clock=clock,
            business_errors=business_errors,
            failure_rules=failure_rules,
            snapshot_meta=snapshot_meta,
        )
        rounds = 0
        while auto_approve and final.get("status") == "awaiting_approval" and rounds < auto_approve_cap:
            rounds += 1
            final = invoke_thread(
                compiled,
                {**final, "entry_mode": "approve"},
                directory,
                clock=clock,
                business_errors=business_errors,
                failure_rules=failure_rules,
                snapshot_meta=snapshot_meta,
            )
    return final


def resume_thread(
    spec: GraphSpec,
    thread_id: str,
    *,
    home: Path,
    clock: Clock,
    decision: str,
    max_steps: int,
    note: str = "",
    engine: str | None = None,
    limits: Mapping[str, int] | None = None,
    enums: Mapping[str, tuple[str, ...]] | None = None,
    allowed_keys: frozenset[str] | set[str] | tuple[str, ...] | Mapping[str, Any] | None = None,
    reducers: Mapping[str, Callable[[Any, Any], Any]] | None = None,
    app_dir: str = DEFAULT_APP_DIR,
    recoverable_phases: Collection[str] = (),
    replay_sources: Collection[str] | None = None,
    max_recover: int = MAX_RECOVER_COUNT,
    business_errors: tuple[type[BaseException], ...] = (),
    failure_rules: Collection[tuple[type[BaseException], str, bool]] | None = None,
    snapshot_meta: Mapping[str, Any] | Callable[[Mapping[str, Any]], Mapping[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """人审结论或失败恢复：`decision` ∈ `approve` / `reject` / `recover`。

    - approve / reject：要求 `status=awaiting_approval`；reject 会把理由写进
      `gate_note`，entry 节点据此回写 `gate.json`；
    - recover：要求 `status=failed`、failure 可恢复、`recover_count < max_recover`，
      且目标 phase（`state.phase` 或 failure.phase）在 `recoverable_phases` 白名单内
      （白名单为空 = 不额外限制）。目标 phase 以 `state["recover_phase"]` 注入；若失败
      现场记录了并行超步的 `frontier` / `frontier_source` 且能唯一确定 fan-out 源，
      `recover_phase` 取该源（重放整个超步，源节点需可重入），白名单仍按失败 phase 判定；
      旧检查点缺 `frontier_source` 时反查歧义即抛 `RecoverRefusedError`。
      恢复授权的最小元数据随失败 state 原子提交（`state["failure"]`），`failure.json`
      只是诊断副本：诊断文件写失败不影响恢复，旧记录也不会被误认作本次失败。
      `replay_sources` 单独授权重放源（None = 不限制）；两者都在本入口一次性校验。

    前置校验全部在锁内完成；不满足时抛 `ThreadStateError` / `RecoverRefusedError`。
    """
    if decision not in ("approve", "reject", "recover"):
        raise ValueError(f"非法 decision：{decision!r}（合法值 approve/reject/recover）")
    directory = thread_dir(home, thread_id, app_dir)
    if not _thread_exists(directory):
        raise ThreadNotFoundError(f"线程不存在：{directory}（先 run）")

    compiled = compile_graph(
        spec,
        max_steps=max_steps,
        engine=engine,
        limits=limits,
        enums=enums,
        allowed_keys=allowed_keys,
        reducers=reducers,
    )
    safe_count("session.resume", decision=decision)
    with span("session.resume_thread", engine=compiled.engine, decision=decision), thread_lock(directory):
        finish_pending(directory)
        state = load_state(directory)
        _refuse_if_poisoned(state, directory, decision)
        if decision in ("approve", "reject"):
            if state.get("status") != "awaiting_approval":
                raise ThreadStateError(
                    f"线程 {thread_id!r} 不是 awaiting_approval（status={state.get('status')!r}）：无可审批的门禁"
                )
            state["entry_mode"] = decision
            if decision == "reject":
                state["gate_note"] = note
        else:
            if state.get("status") != "failed":
                raise ThreadStateError(
                    f"线程 {thread_id!r} 不是 failed（status={state.get('status')!r}）：无可恢复的失败"
                )
            meta = validate_failure_meta(state)
            if meta is not None:
                # 恢复授权随失败 state 原子提交（C03）：failure.json 只是诊断，不参与判定，
                # 旧失败记录也不会被误认作本次失败。
                recoverable = bool(meta["recoverable"])
                count = meta["recover_count"]
                failure_phase = meta["phase"]
            else:
                # 真正的旧检查点（state 里没有 failure 键）：只接受旧格式记录（无 id）。
                # 带 id 的新格式文件说明 state 元数据本应存在：不一致，拒绝。
                try:
                    failure = load_failure(directory)
                except StoreError as exc:
                    raise ThreadStateError(str(exc)) from exc
                if failure and "id" in failure:
                    raise RecoverRefusedError(
                        "失败元数据缺失但 failure.json 是新格式（带 id）：state 与诊断不一致，拒绝恢复"
                    )
                if not failure:
                    raise RecoverRefusedError("不可恢复的失败：failure.json 缺失且 state 无失败元数据")
                recoverable = bool(failure.get("recoverable"))
                count = failure.get("recover_count", 0)
                failure_phase = failure.get("phase")
            if isinstance(count, int) and not isinstance(count, bool) and count < 0:
                # 负数会凭空多出恢复次数：新旧两种格式都拒绝（M5）。
                raise RecoverRefusedError(f"recover_count 非法（负数）：{count!r}：拒绝恢复")
            if not recoverable:
                raise RecoverRefusedError("不可恢复的失败：recoverable=false")
            if isinstance(count, int) and not isinstance(count, bool) and count >= max_recover:
                raise RecoverRefusedError(f"recover 次数已达上限（{max_recover}）：同一失败不许无限复活")
            target = state.get("phase") or failure_phase
            if recoverable_phases and target not in recoverable_phases:
                raise RecoverRefusedError(
                    f"recover 目标 phase 非法：{target!r}（白名单 {sorted(recoverable_phases)}）"
                )
            # 并行超步失败：frontier 是整批的节点名单，frontier_source 是产生它的已执行
            # 节点。若能唯一确定 fan-out 源，就把重入点放回该源，重放整个失败超步
            # （兄弟分支的写入已整批作废）；旧检查点缺 frontier_source 时歧义即拒绝。
            replay = _replay_target(spec, state.get("frontier"), state.get("frontier_source"))
            # 「重放源授权」与「失败节点授权」分开校验，一次性在这里完成（C04）：
            # entry gate 不应再因为替换后的目标拒绝（它同时接受失败 phase 与重放目标）。
            if replay is not None and replay_sources is not None and replay not in replay_sources:
                raise RecoverRefusedError(
                    f"重放源不在白名单：{replay!r}（白名单 {sorted(replay_sources)}）"
                )
            state["entry_mode"] = "recover"
            state["recover_phase"] = replay or target

        return invoke_thread(
            compiled,
            state,
            directory,
            clock=clock,
            business_errors=business_errors,
            failure_rules=failure_rules,
            snapshot_meta=snapshot_meta,
        )


def inspect_thread(
    home: Path,
    thread_id: str,
    *,
    app_dir: str = DEFAULT_APP_DIR,
    fields: tuple[str, ...] = RESULT_FIELDS,
    events_tail: int = 10,
    history: bool = False,
) -> dict[str, Any]:
    """纯读线程摘要（不加锁）：投影字段 + 最近 events；`history=True` 附带快照索引。"""
    directory = thread_dir(home, thread_id, app_dir)
    if not _thread_exists(directory):
        raise ThreadNotFoundError(f"线程不存在：{directory}")
    state = load_effective_state(directory)
    summary = project(state, fields)
    summary["events"] = list(state.get("events") or [])[-events_tail:]
    if history:
        summary["iterations"] = load_history(directory)
        summary["current"] = current_snapshot(directory)
    return summary


def project(state: Mapping[str, Any], fields: tuple[str, ...] = RESULT_FIELDS) -> dict[str, Any]:
    """按字段表投影 state（缺失键显式 None）：CLI result 契约的最小工具。"""
    return {field: state.get(field) for field in fields}
