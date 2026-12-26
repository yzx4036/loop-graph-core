"""线程目录、state 原子写与线程锁（A-04），thread_id 生成（I-02），
产物事务提交与路径守卫（A-05 / A-07），迭代快照与回滚（R-06 / D-04）。

布局：`<home>/<app_dir>/threads/<thread_id>/`，`app_dir` 缺省为框架自己的
`DEFAULT_APP_DIR`（`.loop-graph-core`）；下游可传自己的应用目录名
（如 game-design-workbench 的 `.game-design-workbench`）。

- `thread_id` 只允许单段安全名字（防 `../` 逃逸；拒绝 Windows 保留名与结尾点，全平台统一）；
- 租户隔离（ADR 18）：`validate_tenant_id` 校验租户名，`tenant_app_dir` 把租户映射成
  作用域 app_dir（`<app_dir>/tenants/<tenant_id>`），线程与锁目录随命名空间自然隔离；
- `state.json` 先写同目录临时文件，再 `os.replace` 原子提交（Windows 上对读句柄占用做有界重试）；
- durability 分两级：文件 fsync + rename = 进程崩溃安全；目录 fsync（POSIX）= 断电持久；
- 线程锁 `.lock`：POSIX `fcntl.flock` / Windows `msvcrt.locking`，非阻塞轮询直到
  `LOOP_THREAD_LOCK_TIMEOUT`（默认 10s）超时；同进程线程先过进程内 mutex；
- 节点产物先写 `<thread>/.tmp/<node>-<pid>-<seq>/`，成功后全量提交、任一失败回滚
  （`staged_artifacts`），失败保留暂存并抛 `ArtifactCommitError`；
- 读写两侧共用 `safe_path`：拒绝绝对路径、空段、`.`/`..` 与符号链接；
- 迭代快照 `iterations/<n>/{state,diff}.json` + `history.json` + `current.json`：
  只追加、不可变、回滚不删除（D-04：快照只读，compare 纯读，rollback 持线程锁）。
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import os
import random
import re
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timezone
from pathlib import Path
from typing import Any

from .clock import Clock
from .errors import StorageFailure
from .observability import safe_count, safe_observe

#: home 下的应用目录名（框架默认用自己的名字；下游可传自己的）。
DEFAULT_APP_DIR = ".loop-graph-core"
#: 应用目录下的线程子目录名。
THREADS_DIRNAME = "threads"
#: 应用目录下的租户子目录名（`<app_dir>/tenants/<tenant_id>`，见 `tenant_app_dir`）。
TENANTS_DIRNAME = "tenants"

#: 缺省生成的 thread_id 前缀（下游可传自己的，如 GDW 的 `design`）。
DEFAULT_THREAD_PREFIX = "loop"
#: 生成式 thread_id 的合法前缀：小写字母开头，其余小写字母 / 数字。
PREFIX_RE = re.compile(r"^[a-z][a-z0-9]*$")
#: 显式指定的 thread_id：单段、首字符字母数字、总长 ≤64。
EXPLICIT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: 租户 ID：只允许小写 ASCII（大小写不敏感文件系统上大写会成为同一目录的别名）。
TENANT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

#: Windows 保留设备名（带扩展名也算，如 `nul.txt`）：全平台拒绝，保证可移植。
#: 含微软文档列出的上标数字形式（`COM¹` / `LPT³` 等）。
RESERVED_DEVICE_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
        "com¹",
        "com²",
        "com³",
        "lpt¹",
        "lpt²",
        "lpt³",
    }
)


def check_portable_name(name: str, *, label: str, error: type[ValueError]) -> None:
    """单段名的可移植性检查（G02 / S03）：任何平台都拒绝 Windows 的危险名。

    - 保留设备名（`CON` / `NUL` / `COM1`，含 `nul.txt` 形式）：Windows 上指向设备，
      写入被丢弃或进控制台，锁也无法获取；
    - 结尾点或空格：Windows 会去掉，`abc.` / `abc ` 与 `abc` 是同一路径（别名串线）。
    """
    stem = name.split(".", 1)[0].lower()
    if stem in RESERVED_DEVICE_NAMES:
        raise error(f"{label}不得使用 Windows 保留设备名：{name!r}")
    if name != name.rstrip(" ."):
        raise error(f"{label}不得以点或空格结尾（Windows 上会变成别名）：{name!r}")

#: 4 位随机后缀的字母表（与生成式 id 的字符类一致）。
_SUFFIX_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"
#: 时间戳格式：UTC 紧凑 ISO 8601。
_TIMESTAMP_FORMAT = "%Y%m%dT%H%M%SZ"

#: 线程锁环境变量与默认超时（秒）。
LOCK_TIMEOUT_ENV = "LOOP_THREAD_LOCK_TIMEOUT"
DEFAULT_LOCK_TIMEOUT_S = 10.0
#: 非阻塞轮询间隔。
_LOCK_POLL_INTERVAL_S = 0.05
#: 进程内互斥的最长等待：threading.Lock 的 timeout 过大时会溢出平台时间戳。
_MAX_MUTEX_WAIT_S = 3600.0

#: state 检查点文件名。
STATE_FILE = "state.json"
#: 失败快照文件名（NFR3，02-graph §7：只作诊断，恢复以 state 为准）。
FAILURE_FILE = "failure.json"
#: 线程锁文件名。
LOCK_FILE = ".lock"
#: state 序列化后的硬上限（02-graph §3 / NFR2）：超限直接失败，不静默截断。
MAX_STATE_BYTES = 256 * 1024
#: 节点产物暂存目录名（05 §7.1：`<thread>/.tmp/<node>-<pid>/`）。
TMP_SUBDIR = ".tmp"
#: 进程内暂存序号：与 pid 组合成唯一事务 id，避免同名覆盖失败现场。
_STAGING_SEQUENCE = itertools.count(1)

#: 迭代快照目录与索引文件名（R-06，02-graph §6）。
ITERATIONS_SUBDIR = "iterations"
#: 单轮快照的 diff 文件名（与上一快照逐顶层键比较）。
DIFF_FILE = "diff.json"
#: 快照索引：`history.json` 是摘要列表，`current.json` 是当前迭代指针。
HISTORY_FILE = "history.json"
CURRENT_FILE = "current.json"

#: 持久化对象（state / failure / 快照 / 索引）的 schema 版本。
#: v0 = 无 `schema_version` 字段的旧裸对象；v1 = 显式信封（`_wrap_versioned`）。
SCHEMA_VERSION = 1
#: 信封 `kind` 标记：区分对象用途，读取时校验，避免串读。
_KIND_STATE = "state"
_KIND_FAILURE = "failure"
_KIND_SNAPSHOT_STATE = "snapshot_state"
_KIND_SNAPSHOT_DIFF = "snapshot_diff"
_KIND_CURRENT = "current"
_KIND_HISTORY = "history"


class StoreError(RuntimeError, StorageFailure):
    """存储层运行错误（目录 / 读写 / 锁环境变量非法）。"""


class LockTimeoutError(StoreError):
    """等待线程锁超时。"""


class ThreadConflictError(StoreError):
    """线程目录已存在且非空：拒绝在同一 thread_id 上重复 run（不返回旧结果）。"""


class StateTooLargeError(StoreError):
    """state 序列化后超过 `MAX_STATE_BYTES`：拒绝写入（不产生半成品）。"""


class ThreadIdError(ValueError, StorageFailure):
    """thread_id 非法（格式不符或可能路径逃逸）。"""


class TenantIdError(ValueError, StorageFailure):
    """tenant_id 非法（格式不符、保留设备名或可能路径逃逸）。"""


class UnsafePathError(ValueError, StorageFailure):
    """路径不合法或逃出允许根目录（绝对路径 / `..` / 符号链接）。"""


@dataclass
class ArtifactCommitError(RuntimeError, StorageFailure):
    """产物暂存提交失败；`dirty` 是暂存目录里未提交的文件名。

    原异常挂在 `__cause__` 上，暂存目录保留以便排查 / 手工恢复。
    注意不能 frozen：异常穿过 contextmanager 时会被回填 `__traceback__`，
    frozen dataclass 会抛 FrozenInstanceError 掩盖原始错误。
    """

    dirty: tuple[str, ...]

    def __str__(self) -> str:
        return f"产物提交失败，未提交文件：{list(self.dirty)}"


def _guard_versioned_write(target: Path, *, kind: str, expect: type, label: str) -> None:
    """覆盖前检查已有目标：未知版本/坏形状/损坏文件明确失败且不替换。

    v0 裸对象与同 kind 的 v1 信封允许覆盖；读到 v0 不在读侧回写，只有正常写入才升级。
    """
    if target.is_symlink():
        raise StoreError(f"{label} 不得是符号链接：{target}")
    if not target.exists():
        return
    if not target.is_file():
        raise StoreError(f"{label} 必须是普通文件：{target}")
    try:
        text = target.read_text(encoding="utf-8")
        existing = json.loads(text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StoreError(f"{label} 已有内容不可解析，拒绝覆盖：{target}（{exc}）") from exc
    if _looks_like_versioned_envelope(existing):
        payload = _unwrap_versioned(existing, kind=kind, expect=expect, label=label, source=target)
    else:
        _check_payload_shape(existing, expect=expect, label=label, source=target)
        payload = existing
    _validate_semantic_payload(kind, payload, label=label, source=target)


def _wrap_versioned(kind: str, payload: Any) -> dict[str, Any]:
    """把业务对象包成 v1 信封（`history` 用 `items`，其余用 `payload`）。"""
    body_key = "items" if kind == _KIND_HISTORY else "payload"
    return {"schema_version": SCHEMA_VERSION, "kind": kind, body_key: payload}


def _check_payload_shape(payload: Any, *, expect: type, label: str, source: Path) -> None:
    """校验解包后的业务载荷形状（对象或列表）。"""
    if expect is dict and not isinstance(payload, dict):
        raise StoreError(f"{label} 顶层必须是对象：{source}")
    if expect is list and not isinstance(payload, list):
        raise StoreError(f"{label} 必须是对象列表：{source}")


def _validate_semantic_payload(kind: str, payload: Any, *, label: str, source: Path) -> None:
    """按 kind 校验解包后的业务载荷语义（读侧与覆盖前写保护共用）。

    - `current`：payload 必须是 `{"n": 正整数}`；
    - `history`：payload 必须是对象列表（每个 item 都是 dict）。
    其余 kind 无额外语义约束。
    """
    if kind == _KIND_CURRENT:
        if not isinstance(payload, dict):
            raise StoreError(f"{label} 顶层必须是对象：{source}")
        value = payload.get("n")
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise StoreError(f'{label} 非法（需要 {{"n": 正整数}}）：{source}')
    elif kind == _KIND_HISTORY and (
        not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload)
    ):
        raise StoreError(f"{label} 必须是对象列表：{source}")


#: 框架已知的信封 kind：`schema_version` 搭配其中之一即判为信封（缺 payload 也拒绝）。
_ENVELOPE_KINDS = frozenset(
    {
        _KIND_STATE,
        _KIND_FAILURE,
        _KIND_SNAPSHOT_STATE,
        _KIND_SNAPSHOT_DIFF,
        _KIND_CURRENT,
        _KIND_HISTORY,
    }
)
#: 信封正文字段：出现任一即判为信封（即便 `kind` 不是已知框架 kind）。
_ENVELOPE_BODY_KEYS = frozenset({"payload", "items"})


def _looks_like_versioned_envelope(data: Any) -> bool:
    """区分 v1/未来信封与 v0 业务对象（业务对象可能自带 `schema_version` 键）。

    只有同时带 `schema_version` 且满足以下之一才判为信封：
    1. `kind` 属于已知框架信封 kind 集合（`_ENVELOPE_KINDS`）；
    2. 含 `payload` 或 `items` 正文字段。
    因此旧业务对象 `{"schema_version": 7, "kind": "report"}` 仍按 v0 读取；
    但 `{"schema_version": 1, "kind": "state"}`（缺 payload）按信封拒绝。
    """
    if not isinstance(data, dict) or "schema_version" not in data:
        return False
    kind = data.get("kind")
    if isinstance(kind, str) and kind in _ENVELOPE_KINDS:
        return True
    return bool(_ENVELOPE_BODY_KEYS.intersection(data))


def _unwrap_versioned(
    data: Any,
    *,
    kind: str,
    expect: type,
    label: str,
    source: Path,
) -> Any:
    """解包持久化信封，兼容 v0 裸对象。

    - v0 裸对象 / 列表：按 `expect` 校验后原样返回；
    - 信封（`schema_version` + 已知框架 `kind` 或 `payload`/`items` 字段）：v1 且
      `kind` 匹配时返回载荷；未知/未来高版本、非法版本、kind 不符、载荷形状错误抛
      `StoreError`（明确失败，不静默清空、不自动改写原文件）。
    """
    if _looks_like_versioned_envelope(data):
        version = data.get("schema_version")
        if isinstance(version, bool) or not isinstance(version, int):
            raise StoreError(f"{label} 的 schema_version 非法：{version!r}（需要正整数）：{source}")
        if version > SCHEMA_VERSION:
            raise StoreError(
                f"{label} 的 schema_version={version} 高于支持版本 {SCHEMA_VERSION}（请升级框架）：{source}"
            )
        if version != SCHEMA_VERSION:
            raise StoreError(
                f"{label} 的 schema_version 不受支持：{version}（支持 {SCHEMA_VERSION}）：{source}"
            )
        actual_kind = data.get("kind")
        if actual_kind != kind:
            raise StoreError(f"{label} 信封 kind 不符：{actual_kind!r}（期望 {kind!r}）：{source}")
        body_key = "items" if expect is list else "payload"
        if body_key not in data:
            raise StoreError(f"{label} 信封缺少 {body_key!r} 字段：{source}")
        payload = data[body_key]
        _check_payload_shape(payload, expect=expect, label=label, source=source)
        return payload
    _check_payload_shape(data, expect=expect, label=label, source=source)
    return data


def validate_thread_id(thread_id: str) -> str:
    """校验 thread_id 是安全的单段目录名，返回原值；非法抛 `ThreadIdError`。

    除字符形状外还拒绝 Windows 保留设备名与结尾点/空格（全平台统一，保证可移植）。
    """
    if not isinstance(thread_id, str) or not EXPLICIT_ID_RE.fullmatch(thread_id):
        raise ThreadIdError(
            f"非法 thread_id：{thread_id!r}（须匹配 {EXPLICIT_ID_RE.pattern}，禁止路径分隔符）"
        )
    check_portable_name(thread_id, label="thread_id", error=ThreadIdError)
    return thread_id


def validate_tenant_id(tenant_id: str) -> str:
    """校验 tenant_id 是安全的单段名字，返回原值；非法抛 `TenantIdError`。

    只接受小写 ASCII：`[a-z0-9][a-z0-9._-]{0,63}`。拒绝大写字母（在 Windows /
    大小写不敏感的 macOS 文件系统上 `Acme` 与 `acme` 会落到同一目录，破坏租户隔离）、
    `.` / `..`、路径分隔符、Windows 保留设备名与结尾点 / 空格（全平台统一，保证可移植）。
    """
    if not isinstance(tenant_id, str) or not TENANT_ID_RE.fullmatch(tenant_id):
        raise TenantIdError(
            f"非法 tenant_id：{tenant_id!r}（tenant_id 必须使用小写 ASCII，"
            f"须匹配 {TENANT_ID_RE.pattern}，禁止路径分隔符）"
        )
    check_portable_name(tenant_id, label="tenant_id", error=TenantIdError)
    return tenant_id


def tenant_app_dir(app_dir: str = DEFAULT_APP_DIR, tenant_id: str | None = None) -> str:
    """租户作用域的 app_dir：`tenant_id=None` 原样返回 `app_dir`（无租户，完全兼容）。

    给定 tenant_id 时先校验（非法抛 `TenantIdError`），返回
    `f"{app_dir}/tenants/{tenant_id}"`；作为 `app_dir` 传给 `threads_root` /
    `thread_dir` / `repo_lock_dir` 即得到租户隔离的线程与锁目录。
    租户身份须来自服务端鉴权后的可信上下文；本函数只做格式校验与命名空间隔离。
    """
    if tenant_id is None:
        return app_dir
    validate_tenant_id(tenant_id)
    return f"{app_dir}/{TENANTS_DIRNAME}/{tenant_id}"


def _validate_prefix(prefix: str) -> str:
    """校验生成式 thread_id 前缀（小写字母开头，仅小写字母 / 数字）。"""
    if not isinstance(prefix, str) or not PREFIX_RE.fullmatch(prefix):
        raise ThreadIdError(f"非法 thread_id 前缀：{prefix!r}（须匹配 {PREFIX_RE.pattern}）")
    return prefix


def generated_thread_id_re(prefix: str) -> re.Pattern[str]:
    """生成式 thread_id 的形状：`<prefix>-<UTC 时间戳>-<4 位后缀>`。

    prefix 必须匹配 `^[a-z][a-z0-9]*$`，非法抛 `ThreadIdError`。
    """
    _validate_prefix(prefix)
    return re.compile(rf"^{re.escape(prefix)}-\d{{8}}T\d{{6}}Z-[0-9a-z]{{4}}$")


def new_thread_id(clock: Clock, rng: random.Random, *, prefix: str = DEFAULT_THREAD_PREFIX) -> str:
    """生成缺省 thread_id：`<prefix>-<UTC 时间戳>-<4 位随机>`。

    `prefix` 缺省 `loop`；clock 与 rng 都由调用方注入，保证同 seed 同 clock 可复现。
    """
    _validate_prefix(prefix)
    timestamp = clock.now().astimezone(timezone.utc).strftime(_TIMESTAMP_FORMAT)
    suffix = "".join(rng.choice(_SUFFIX_ALPHABET) for _ in range(4))
    return f"{prefix}-{timestamp}-{suffix}"


def threads_root(home: Path, app_dir: str = DEFAULT_APP_DIR) -> Path:
    """线程根 `<home>/<app_dir>/threads`（纯路径拼接：不创建、不解析、不校验）。"""
    return Path(home) / app_dir / THREADS_DIRNAME


#: 仓库级锁目录名（同一仓库的 apply/revert 跨线程串行化）。
LOCKS_DIRNAME = "locks"


def _safe_app_dir_root(home: Path, app_dir: str) -> tuple[Path, Path]:
    """解析 home 并逐段校验 `app_dir`，返回 `(resolved_home, app_dir_root)`。

    `thread_dir` 与 `repo_lock_dir` 共用（两者都必须把租户作用域 app_dir 限制在
    resolved home 内且不写穿符号链接）。拒绝：
    - 非字符串 / 空 app_dir、绝对路径、含 `\\`、空段 / `.` / `..`；
    - home resolve 异常、任一段是符号链接、resolve 失败；
    - 解析后逃出 resolved home 或与逐段拼接的候选路径不一致。
    任何违规统一抛 `ThreadIdError`（与 `thread_dir` 既有口径一致）。
    """
    if not isinstance(app_dir, str) or not app_dir:
        raise ThreadIdError(f"非法 app_dir：{app_dir!r}（必须是非空相对路径）")
    if "\\" in app_dir or app_dir.startswith("/") or Path(app_dir).is_absolute():
        raise ThreadIdError(f"非法 app_dir：{app_dir!r}（禁止绝对路径与反斜杠）")
    segments = app_dir.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise ThreadIdError(f"非法 app_dir：{app_dir!r}（禁止空段 / . / ..）")
    try:
        base = Path(home).resolve()
    except (OSError, RuntimeError) as exc:
        raise ThreadIdError(f"home 路径无法解析：{home}（{exc}）") from exc
    root = base
    for segment in segments:
        root = root / segment
        if root.is_symlink():
            raise ThreadIdError(f"应用目录不得是符号链接：{root}")
    candidate = root
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        raise ThreadIdError(f"应用目录无法解析：{app_dir!r}（{exc}）") from exc
    if not resolved.is_relative_to(base):
        raise ThreadIdError(f"app_dir 逃逸 home：{app_dir!r} -> {resolved}")
    if resolved != candidate:
        # 中间组件是链接（逐段检查之外的兜底）。
        raise ThreadIdError(f"app_dir 路径含符号链接：{app_dir!r} -> {resolved}")
    return base, candidate


def repo_lock_dir(home: Path, repo: Path, *, app_dir: str = DEFAULT_APP_DIR) -> Path:
    """同一仓库共享的锁目录：`<home>/<app_dir>/locks/repo-<sha256[:16]>`。

    `app_dir` 经 `_safe_app_dir_root` 校验（拒绝绝对路径 / `..` / 符号链接 / 逃逸），
    `locks` 与最终锁目录同样不得是符号链接。非法路径抛 `ThreadIdError`。
    用法：``with thread_lock(repo_lock_dir(home, repo)):``。锁序恒为
    **线程锁 → 仓库锁**（所有入口同一顺序，避免死锁）。
    """
    resolved = str(Path(repo).expanduser().resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:16]
    base, root = _safe_app_dir_root(home, app_dir)
    locks = root / LOCKS_DIRNAME
    if locks.is_symlink():
        raise ThreadIdError(f"锁目录不得是符号链接：{locks}")
    directory = locks / f"repo-{digest}"
    if directory.is_symlink():
        raise ThreadIdError(f"仓库锁目录不得是符号链接：{directory}")
    try:
        resolved_dir = directory.resolve()
    except (OSError, RuntimeError) as exc:
        raise ThreadIdError(f"仓库锁目录无法解析：{directory}（{exc}）") from exc
    if not resolved_dir.is_relative_to(base):
        raise ThreadIdError(f"仓库锁目录逃逸 home：{directory} -> {resolved_dir}")
    if resolved_dir != directory:
        raise ThreadIdError(f"仓库锁路径含符号链接：{directory} -> {resolved_dir}")
    return directory


def thread_dir(home: Path, thread_id: str, app_dir: str = DEFAULT_APP_DIR) -> Path:
    """线程目录 `<home>/<app_dir>/threads/<thread_id>/`。

    `app_dir` 缺省 `.loop-graph-core`；下游传自己的应用目录名（如 `.game-design-workbench`）。
    先校验 thread_id（拒绝 `../`、绝对路径等逃逸），再用 `_safe_app_dir_root` 校验
    `app_dir`（home 先 resolve，逐段拒绝符号链接与逃逸）；其下的 `threads` 与
    `thread_id` 目录都不得是符号链接，最终路径必须落在 resolved home 内。
    任何违规抛 `ThreadIdError`。
    """
    validate_thread_id(thread_id)
    base, root = _safe_app_dir_root(home, app_dir)
    threads = root / THREADS_DIRNAME
    if threads.is_symlink():
        raise ThreadIdError(f"线程根不得是符号链接：{threads}")
    directory = threads / thread_id
    if directory.is_symlink():
        raise ThreadIdError(f"线程目录不得是符号链接：{directory}")
    # 双保险：即使校验被绕过，也不允许落到 resolved home 之外。
    try:
        resolved = directory.resolve()
    except (OSError, RuntimeError) as exc:
        raise ThreadIdError(f"线程目录无法解析：{thread_id!r}（{exc}）") from exc
    if not resolved.is_relative_to(base):
        raise ThreadIdError(f"thread_id 逃逸线程目录：{thread_id!r} -> {resolved}")
    if resolved != directory:
        # 中间组件是链接（上面的逐段检查之外再兜底一次）。
        raise ThreadIdError(f"线程路径含符号链接：{thread_id!r} -> {resolved}")
    return directory


def trusted_root(directory: Path) -> Path:
    """受信存储根：线程目录自身不得是符号链接（读写共用，S03）。

    根由 `thread_dir` 校验；这里在每次持久化对象访问前复查。
    父级允许是链接（用户自己的 home 可以是链接），只拒绝最后一级。

    **承诺边界（M4，如实声明）**：只拒绝「访问开始前已经存在」的链接根。
    检查与实际 open/replace 之间的并发换链无法在纯路径 API 上完全消除
    （需要目录句柄相对操作：POSIX 可尽力，Windows 没有 stdlib 手段）；
    写侧的提交点会再复查一次，缩小窗口但不宣称完全免疫。
    """
    root = Path(directory)
    if root.is_symlink():
        raise StoreError(f"线程目录不得是符号链接：{root}")
    return root


def _lock_timeout(timeout_s: float | None) -> float:
    """解析超时：显式参数优先，否则读环境变量，默认 10s。

    必须是**有限非负数**：NaN / ±inf / 负数一律 StoreError，
    否则轮询截止时间会失效（NaN 比较恒假 → 无限轮询）。
    """
    if timeout_s is not None:
        value = float(timeout_s)
        source = "timeout_s 参数"
    else:
        raw = os.environ.get(LOCK_TIMEOUT_ENV)
        if raw is None or raw == "":
            return DEFAULT_LOCK_TIMEOUT_S
        try:
            value = float(raw)
        except ValueError as exc:
            raise StoreError(f"{LOCK_TIMEOUT_ENV} 非法：{raw!r}（需要秒数）") from exc
        source = LOCK_TIMEOUT_ENV
    if not math.isfinite(value) or value < 0:
        raise StoreError(f"线程锁超时非法（{source}）：{value!r}（需有限非负数）")
    return value


def _try_acquire(fd: int) -> bool:
    """尝试非阻塞加锁一次；成功 True，被别人占用 False。"""
    if sys.platform == "win32":  # pragma: no cover - 本机是 POSIX，Windows 分支由 CI 真跑
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
            # 写入会移动文件指针：msvcrt 从当前位置开始锁，必须回到 0，
            # 否则解锁（从 0 开始）会对不上而抛 PermissionError。
            os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    else:
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True


def _release(fd: int) -> None:
    """释放锁（关闭 fd 也会释放，但显式解锁语义更清楚）。"""
    if sys.platform == "win32":  # pragma: no cover - Windows 分支由 CI 真跑
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


#: 进程内互斥表：OS 咨询锁不能可靠地排除同进程的多个线程
#: （flock 按打开文件描述计、msvcrt 按句柄计），因此每个锁路径先过一把进程内 mutex。
#: 引用计数随持有/等待者增减，归零即删除条目（注册表不会随线程数无限增长，C06）。
_PROCESS_LOCKS: dict[str, threading.Lock] = {}
_PROCESS_LOCKS_REFS: dict[str, int] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


def _process_lock_key(path: Path) -> str:
    """进程内互斥键：规范化绝对路径（Windows 路径大小写不敏感）。"""
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _process_lock_for(path: Path) -> threading.Lock:
    """同一锁文件路径对应同一把进程内 mutex；取得一个引用（必须配对 `_release_process_lock`）。"""
    key = _process_lock_key(path)
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = _PROCESS_LOCKS[key] = threading.Lock()
        _PROCESS_LOCKS_REFS[key] = _PROCESS_LOCKS_REFS.get(key, 0) + 1
        return lock


def _release_process_lock(path: Path) -> None:
    """释放一个引用；归零时移除条目（等待者/持有者都计过引用，故不会有孤儿锁）。"""
    key = _process_lock_key(path)
    with _PROCESS_LOCKS_GUARD:
        refs = _PROCESS_LOCKS_REFS.get(key, 0) - 1
        if refs > 0:
            _PROCESS_LOCKS_REFS[key] = refs
        else:
            _PROCESS_LOCKS_REFS.pop(key, None)
            _PROCESS_LOCKS.pop(key, None)


def _same_inode(fd: int, path: Path) -> bool:
    """打开的 fd 是否仍指向 path 处的文件（等待期间锁文件可能被清理重建）。"""
    try:
        on_disk = os.stat(path)
    except FileNotFoundError:
        return False
    held = os.fstat(fd)
    return (on_disk.st_dev, on_disk.st_ino) == (held.st_dev, held.st_ino)


def _acquire_lock_fd(lock_path: Path, timeout: float) -> int:
    """打开并锁定锁文件，返回 fd；等待期间目录/文件被清理时重试。

    与 bugfix-loop `runner._acquire_lock` 同口径：空线程目录的清理可能发生在我们
    mkdir 与 open 之间，或在等待期间把锁文件 unlink 掉；两种情况都在同一截止时间内
    重试，绝不产生两把互不相干的锁。
    """
    deadline = time.monotonic() + max(timeout, 0.0)
    delay = _LOCK_POLL_INTERVAL_S
    while True:
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        except (FileNotFoundError, FileExistsError):
            if time.monotonic() >= deadline:
                raise LockTimeoutError(f"等待线程锁超时（{timeout}s）：{lock_path}") from None
            time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
            delay = min(0.2, delay * 2)
            continue
        try:
            while not _try_acquire(fd):
                if time.monotonic() >= deadline:
                    raise LockTimeoutError(f"等待线程锁超时（{timeout}s）：{lock_path}")
                time.sleep(min(_LOCK_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))
            if _same_inode(fd, lock_path):
                return fd
        except BaseException:
            os.close(fd)
            raise
        # 锁文件在等待期间被删除（空线程清理）：释放并重试新路径。
        _release(fd)
        os.close(fd)
        if time.monotonic() >= deadline:
            raise LockTimeoutError(f"等待线程锁超时（{timeout}s）：{lock_path}")


def _acquire_process_mutex(mutex: threading.Lock, deadline: float) -> bool:
    """等待进程内 mutex 直到共享 deadline，成功返回 True。

    `threading.Lock` 的单次 timeout 有平台上限（`_MAX_MUTEX_WAIT_S`，过大时会溢出平台
    时间戳）：预算更长时分段等待，每段之后检查总 deadline 是否还有剩余（M6），
    不会因为一个分段到期就提前结束调用方给的等待预算。
    """
    while True:
        remaining = max(0.0, deadline - time.monotonic())
        if mutex.acquire(timeout=min(remaining, _MAX_MUTEX_WAIT_S)):
            return True
        if time.monotonic() >= deadline:
            return False


def _remove_unused_thread_dir(lock_path: Path) -> None:
    """块结束时若无 state 且目录里只剩锁文件，则清理目录（best-effort）。

    清理发生在持锁期间：等待者通过 inode 复检发现锁文件已被换掉，重试新路径，
    不会分裂成两把独立的锁。Windows 上被持有的锁文件无法删除，失败即放弃。
    """
    directory = lock_path.parent
    try:
        if (directory / STATE_FILE).exists():
            return
        if any(child.name != LOCK_FILE for child in directory.iterdir()):
            return
        try:
            lock_path.unlink()
        except OSError:
            return
        directory.rmdir()
    except OSError:
        pass


@contextmanager
def thread_lock(
    directory: Path,
    timeout_s: float | None = None,
    *,
    cleanup_if_unused: bool = False,
) -> Iterator[None]:
    """对线程目录加排他锁（`<thread_dir>/.lock`），超时抛 `LockTimeoutError`。

    先取进程内 mutex（排除同进程线程），再轮询 OS 锁（排除其它进程）；
    两阶段共用一个 monotonic deadline，总等待 ≈ `timeout`（不是 2×）。
    非阻塞轮询（间隔 50ms）换取跨平台统一的可控超时；退出上下文即释放。
    `cleanup_if_unused=True` 时，块结束若线程目录仍无 state，则清理空目录。
    """
    timeout = _lock_timeout(timeout_s)
    directory = Path(directory)
    lock_path = directory / LOCK_FILE

    # 两阶段（进程内 mutex → OS 锁）共用一个 monotonic deadline：总等待 ≈ timeout，
    # 而不是每阶段各等一个 timeout（C02）。
    deadline = time.monotonic() + max(timeout, 0.0)
    started = time.perf_counter()
    mutex = _process_lock_for(lock_path)
    try:
        if not _acquire_process_mutex(mutex, deadline):
            safe_count("store.thread_lock", outcome="timeout")
            raise LockTimeoutError(f"等待线程锁超时（{timeout}s）：{lock_path}")
        try:
            try:
                fd = _acquire_lock_fd(lock_path, timeout=max(0.0, deadline - time.monotonic()))
            except LockTimeoutError:
                safe_count("store.thread_lock", outcome="timeout")
                raise
            try:
                # 只记等待时长与结果，不记锁文件路径（路径内容不进观测字段）。
                safe_observe("store.thread_lock.wait_ms", (time.perf_counter() - started) * 1000.0)
                safe_count("store.thread_lock", outcome="acquired")
                yield
            finally:
                # 清理必须在仍持有 OS 锁时进行：否则别的进程可能已拿到锁，
                # 我们会把它的锁文件删掉，导致同一线程出现两把互不相干的锁。
                if cleanup_if_unused:
                    _remove_unused_thread_dir(lock_path)
                _release(fd)
                os.close(fd)
        finally:
            mutex.release()
    finally:
        _release_process_lock(lock_path)


#: `os.replace` 遇到 Windows 共享冲突时的重试窗口（读者持句柄的窗口通常是毫秒级）。
REPLACE_RETRY_S = 1.0
_REPLACE_RETRY_INITIAL_S = 0.005
#: 只有 Windows 需要重试：POSIX 的 rename 不受读句柄影响，权限错误应立即暴露（M1）。
_REPLACE_RETRIES = sys.platform == "win32"


def _replace_with_retry(source: Path, target: Path) -> None:
    """`os.replace`，对 Windows「目标被读句柄占用」做有界重试（G03）。

    Windows 上替换一个正被其他句柄打开（未共享删除）的文件会抛
    PermissionError（WinError 5）；纯读窗口通常是毫秒级，短重试即可消化。
    超过窗口仍失败则原样抛出（保留为 `StoreError.__cause__`）。
    **只在 Windows 重试**：POSIX 上的 PermissionError 是真实权限问题，第一次就抛。
    """
    if not _REPLACE_RETRIES:
        os.replace(source, target)
        return
    deadline = time.monotonic() + REPLACE_RETRY_S
    delay = _REPLACE_RETRY_INITIAL_S
    while True:
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
            delay = min(0.1, delay * 2)


def _fsync_dir(directory: Path) -> bool:
    """目录 fsync（POSIX）：让 rename / 新建目录项本身落盘（C07 / M5）。

    只影响**断电/掉盘持久性**；**进程崩溃安全**已由文件 fsync + `os.replace` 保证。
    成功返回 True；平台不支持或失败返回 False（持久性降级），不抛异常：
    业务写入已经成功，降级通过返回值与 `store.fsync_dir` 观测信号暴露。
    Windows 没有 stdlib 的目录句柄刷新手段（需 CreateFile + FlushFileBuffers）。
    """
    if sys.platform == "win32":  # pragma: no cover - Windows 无 stdlib 目录 fsync
        safe_count("store.fsync_dir", outcome="unsupported")
        return False
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:  # pragma: no cover - 平台不支持目录 fd
        safe_count("store.fsync_dir", outcome="error")
        return False
    try:
        os.fsync(fd)  # pragma: no cover - POSIX 分支由 CI 真跑
    except OSError:  # pragma: no cover
        safe_count("store.fsync_dir", outcome="error")
        return False
    finally:
        os.close(fd)
    safe_count("store.fsync_dir", outcome="ok")
    return True


def save_state(directory: Path, state: Mapping[str, Any], *, max_bytes: int | None = None) -> None:
    """原子写 `state.json`（v1 信封）：同目录临时文件 → fsync → `os.replace`。

    R-12 体积守卫：序列化后的信封按 UTF-8 字节数计，超过上限（缺省 `MAX_STATE_BYTES`
    = 256 KB，可经 `max_bytes` 收紧/放宽）抛 `StateTooLargeError`，不写临时文件、
    不 `os.replace`，旧 `state.json` 保持不变。其余失败同样清理临时文件、保留旧文件。
    """
    directory = trusted_root(Path(directory))
    started = time.perf_counter()
    envelope = _wrap_versioned(_KIND_STATE, dict(state))
    payload = json.dumps(envelope, ensure_ascii=False, indent=2) + "\n"
    size = len(payload.encode("utf-8"))
    limit = MAX_STATE_BYTES if max_bytes is None else max_bytes
    try:
        if size > limit:
            raise StateTooLargeError(f"state 体积超上限：{size} 字节 > {limit} 字节，拒绝写入")

        created = not directory.exists()
        directory.mkdir(parents=True, exist_ok=True)
        if created:
            # 新建的线程目录项本身也要落盘，断电后目录才存在（M5）。
            _fsync_dir(directory.parent)
        target = directory / STATE_FILE

        fd, tmp_name = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=directory)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            # 提交前复查受信根：进入检查之后被换成链接时不再提交（M4 的已声明边界）。
            trusted_root(directory)
            _guard_versioned_write(target, kind=_KIND_STATE, expect=dict, label="state.json")
            try:
                _replace_with_retry(tmp_path, target)
            except OSError as exc:
                # 重试窗口内仍被占用（或磁盘错误）：统一成 StoreError，不抛裸 OSError（G03）。
                raise StoreError(f"state.json 替换失败（可能有读者持有句柄）：{target}（{exc}）") from exc
            _fsync_dir(directory)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    except BaseException:
        safe_count("store.save_state", outcome="error")
        raise
    else:
        safe_count("store.save_state", outcome="ok")
        safe_observe("store.save_state.bytes", float(size))
    finally:
        safe_observe("store.save_state.duration_ms", (time.perf_counter() - started) * 1000.0)


def load_state(directory: Path) -> dict[str, Any]:
    """读回 `state.json` 的业务 state dict；不存在/损坏/未知版本抛 `StoreError`。

    兼容 v0 裸对象与 v1 信封（解包 `payload`）；`state.json` 自身是符号链接时拒绝
    （不跟随，S03）。读到 v0 不回写、不就地迁移。
    """
    path = trusted_root(Path(directory)) / STATE_FILE
    if path.is_symlink():
        raise StoreError(f"state.json 不得是符号链接：{path}")
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise StoreError(f"state.json 不存在：{path}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise StoreError(f"state.json 读取失败：{path}（{exc}）") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise StoreError(f"state.json 不是合法 JSON：{path}") from exc
    return _unwrap_versioned(data, kind=_KIND_STATE, expect=dict, label="state.json", source=path)


def safe_path(root: Path, relative: str) -> Path:
    """把相对路径规范化解析到 `root` 内（读写两侧共用，A-07）。

    拒绝：非字符串 / 空串、绝对路径、空段与 `.` / `..` 段、解析后逃出根目录、
    以及任何符号链接组件（即使指向内部也不写穿链接）。
    返回 `resolve()` 后的绝对路径；路径不必已存在。
    """
    if not isinstance(relative, str) or not relative:
        raise UnsafePathError(f"路径必须是非空字符串：{relative!r}")
    if Path(relative).is_absolute():
        raise UnsafePathError(f"禁止绝对路径：{relative!r}")
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise UnsafePathError(f"路径必须是规范化的相对路径（禁止空段 / . / ..）：{relative!r}")
    # 保留名 / 结尾点空格在 Windows 上是设备或别名：全平台统一拒绝（S03）。
    for part in parts:
        check_portable_name(part, label="路径段", error=UnsafePathError)

    base = Path(root)
    if base.is_symlink():
        # 根自身是链接时 resolve() 会跟随到别处：先拒绝（M3 / S03）。
        raise UnsafePathError(f"根目录不得是符号链接：{base}")
    try:
        base = base.resolve()
        candidate = base.joinpath(*parts)
        resolved = candidate.resolve()
    except (OSError, RuntimeError) as exc:  # 符号链接环等
        raise UnsafePathError(f"路径无法解析：{relative!r}（{exc}）") from exc
    if not resolved.is_relative_to(base):
        raise UnsafePathError(f"路径逃出根目录：{relative!r} -> {resolved}")
    if resolved != candidate:
        # 存在符号链接组件：读取不跟随，写入更不得穿越。
        raise UnsafePathError(f"不允许符号链接：{relative!r} -> {resolved}")
    return resolved


def _staging_entries(staging: Path) -> tuple[list[str], list[str]]:
    """遍历暂存目录（绝不跟随链接）：返回（普通文件, 不可接受条目）。

    不可接受条目 = 符号链接 / 设备 / FIFO 等非普通文件；子目录递归进入，
    但目录本身是链接时只登记为不可接受，不进入。
    """
    files: list[str] = []
    unsafe: list[str] = []
    pending: list[tuple[Path, str]] = [(staging, "")]
    while pending:
        directory, prefix = pending.pop()
        for entry in os.scandir(directory):
            name = f"{prefix}{entry.name}"
            if entry.is_symlink():
                unsafe.append(name)
            elif entry.is_dir(follow_symlinks=False):
                pending.append((Path(entry.path), f"{name}/"))
            elif entry.is_file(follow_symlinks=False):
                files.append(name)
            else:
                unsafe.append(name)
    return sorted(files), sorted(unsafe)


def _staging_names(staging: Path) -> tuple[str, ...]:
    """暂存目录里的全部非目录条目名（不跟随链接）。"""
    files, unsafe = _staging_entries(staging)
    return tuple(sorted(files + unsafe))


def _rollback(
    targets: Mapping[str, Path],
    staging: Path,
    moved: list[str],
    backups: Mapping[str, Path],
) -> None:
    """提交失败的回滚：已提交的新文件移回暂存，再恢复被备份的旧目标。

    回滚自身失败不掩盖原始错误（残留由 `ArtifactCommitError` 与保留的暂存目录暴露）。
    """
    for name in reversed(moved):
        try:
            os.replace(targets[name], staging / name)
        except OSError:
            pass
    for name, backup in backups.items():
        try:
            os.replace(backup, targets[name])
        except OSError:
            pass


@contextmanager
def staged_artifacts(directory: Path, node: str) -> Iterator[Path]:
    """节点产物事务：yield 唯一暂存目录，退出时全量提交或回滚保留。

    - 暂存目录 `<thread>/.tmp/<node>-<pid>-<seq>/`：进程内递增序号保证唯一，
      同名已存在时**拒绝**（绝不删除先前失败留下的现场）；
    - 路径链（含 `.tmp`）先过 `safe_path`：符号链接一律拒绝，绝不跟随；
    - 正常退出：逐项 `lstat` 只接受普通文件（符号链接 / 其他类型 → 失败），
      目标名经 `safe_path` 校验，备份既有目标后逐个 `os.replace`；任一失败
      回滚到提交前状态（恢复备份），`ArtifactCommitError.dirty` 列出全部暂存文件；
    - 节点异常：保留暂存目录，抛 `ArtifactCommitError(dirty=...)`，原异常挂在
      `__cause__`；正式目录不出现该暂存里的任何文件。
    """
    target_dir = trusted_root(Path(directory))
    if not isinstance(node, str) or not node or node in (".", "..") or "/" in node or "\\" in node:
        raise UnsafePathError(f"非法节点名：{node!r}")

    staging_name = f"{node}-{os.getpid()}-{next(_STAGING_SEQUENCE)}"
    # 路径链（含 .tmp）先规范化：.tmp 是符号链接（指向外部或内部）时直接拒绝。
    staging = safe_path(target_dir, f"{TMP_SUBDIR}/{staging_name}")
    if staging.exists():
        raise StoreError(f"暂存目录已存在，拒绝覆盖失败现场：{staging}")
    tmp_root = target_dir / TMP_SUBDIR
    if tmp_root.exists() and not tmp_root.is_dir():
        raise StoreError(f"暂存根不是目录：{tmp_root}")
    staging.mkdir(parents=True)

    try:
        yield staging
    except Exception as exc:
        raise ArtifactCommitError(_staging_names(staging)) from exc

    files, unsafe = _staging_entries(staging)
    if unsafe:
        # 源侧符号链接 / 特殊文件：不提交、不移入正式目录，暂存保留。
        raise ArtifactCommitError(tuple(sorted(files + unsafe)))

    # 先整体校验目标名，再动手移动。
    targets: dict[str, Path] = {}
    try:
        for name in files:
            if "/" in name:
                raise UnsafePathError(f"产物名必须是单段文件名：{name!r}")
            targets[name] = safe_path(target_dir, name)
    except UnsafePathError as exc:
        raise ArtifactCommitError(tuple(files)) from exc

    backups: dict[str, Path] = {}
    moved: list[str] = []
    try:
        for name in files:
            if targets[name].exists():
                backup_root = staging / ".backup"
                backup_root.mkdir(exist_ok=True)
                os.replace(targets[name], backup_root / name)
                backups[name] = backup_root / name
        for name in files:
            os.replace(staging / name, targets[name])
            moved.append(name)
    except OSError as exc:
        _rollback(targets, staging, moved, backups)
        raise ArtifactCommitError(tuple(files)) from exc

    try:
        shutil.rmtree(staging)
    except OSError as exc:
        raise StoreError(f"暂存目录清理失败：{staging}（{exc}）") from exc
    if staging.exists():
        raise StoreError(f"暂存目录清理失败：{staging}")
    try:
        tmp_root.rmdir()
    except OSError:
        # 还有其他暂存（并发线程 / 先前失败遗留）：保留父目录。
        pass


def save_json_atomic(
    directory: Path, name: str, data: Any, *, version_guard: Callable[[Path], None] | None = None
) -> Path:
    """原子写线程目录下的 JSON 文件：同目录临时文件 → fsync → `os.replace`。

    用于 `artifacts.json` 这类提交点文件：中途失败时旧文件保持完整、新文件不出现，
    临时文件会被清理。返回目标路径。
    """
    target = safe_path(trusted_root(Path(directory)), name)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}-", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            trusted_root(Path(directory))  # 提交前复查：检查后被换链则不再提交（M4）
            if version_guard is not None:
                version_guard(target)
            _replace_with_retry(tmp_path, target)
        except OSError as exc:
            raise StoreError(f"原子写替换失败（可能有读者持有句柄）：{target}（{exc}）") from exc
        _fsync_dir(target.parent)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def _save_versioned_object(
    directory: Path, name: str, kind: str, payload: Mapping[str, Any]
) -> Path:
    """把对象包进 v1 信封后原子写（failure / 快照 state,diff / current）。"""

    def _guard(target: Path) -> None:
        _guard_versioned_write(target, kind=kind, expect=dict, label=name)

    return save_json_atomic(
        directory,
        name,
        _wrap_versioned(kind, dict(payload)),
        version_guard=_guard,
    )


def _save_history(root: Path, history: list[dict[str, Any]]) -> Path:
    """把 history 摘要列表包进 v1 信封后原子写（`items` 键）。"""

    def _guard(target: Path) -> None:
        _guard_versioned_write(target, kind=_KIND_HISTORY, expect=list, label=HISTORY_FILE)

    return save_json_atomic(
        root,
        HISTORY_FILE,
        _wrap_versioned(_KIND_HISTORY, list(history)),
        version_guard=_guard,
    )


def save_failure(directory: Path, failure: Mapping[str, Any]) -> Path:
    """原子写 `failure.json`（v1 信封）：返回目标路径。

    失败快照只是诊断：恢复以 `state.json` 为准（02-graph §7），因此写入失败
    不得掩盖原始错误，调用方负责吞掉异常。
    """
    return _save_versioned_object(directory, FAILURE_FILE, _KIND_FAILURE, failure)


def load_failure(directory: Path) -> dict[str, Any] | None:
    """读回 `failure.json` 的业务对象：不存在返回 None；损坏/未知版本抛 `StoreError`。

    兼容 v0 裸对象与 v1 信封（解包 `payload`）；`failure.json` 自身是符号链接时
    拒绝（不跟随，S03）。
    """
    path = trusted_root(Path(directory)) / FAILURE_FILE
    if path.is_symlink():
        raise StoreError(f"failure.json 不得是符号链接：{path}")
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise StoreError(f"failure.json 读取失败：{path}（{exc}）") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise StoreError(f"failure.json 不是合法 JSON：{path}") from exc
    return _unwrap_versioned(data, kind=_KIND_FAILURE, expect=dict, label="failure.json", source=path)


# --- 迭代快照与回滚（R-06 / D-04，02-graph §6）---------------------------------


def iterations_dir(directory: Path) -> Path:
    """线程的快照根 `<thread>/iterations/`（不创建目录）。"""
    return Path(directory) / ITERATIONS_SUBDIR


def _snapshot_root(directory: Path) -> Path:
    """快照根；它是符号链接时拒绝（与 `safe_path` 同一安全口径，不写穿链接）。"""
    root = iterations_dir(trusted_root(Path(directory)))
    if root.is_symlink():
        raise StoreError(f"快照根不得是符号链接：{root}")
    return root


#: 快照事务日志与暂存目录前缀：多文件提交先写暂存目录与日志，发布后再登记索引。
PENDING_FILE = ".pending.json"
STAGING_PREFIX = ".staging-"
#: 进程内暂存序号（与 pid 组合成唯一名）。
_SNAPSHOT_SEQUENCE = itertools.count(1)


def _read_json_regular(path: Path, label: str, *, default: Any) -> Any:
    """只读普通 JSON 文件：符号链接 / 目录 / 设备一律拒绝；不存在返回 default。

    快照元数据（current / history / 事务日志 / 快照 state）共用：绝不跟随链接，
    也就不会把链接目标的内容读出来回显。
    """
    if path.is_symlink():
        raise StoreError(f"{label} 不得是符号链接：{path}")
    if not path.exists():
        return default
    if not path.is_file():
        raise StoreError(f"{label} 必须是普通文件：{path}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise StoreError(f"{label} 读取失败：{path}（{exc}）") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise StoreError(f"{label} 不是合法 JSON：{path}") from exc


def _read_pending(root: Path) -> dict[str, Any] | None:
    """读快照事务日志；不存在返回 None（损坏 / 非对象 / 链接 → StoreError）。"""
    data = _read_json_regular(root / PENDING_FILE, "快照事务日志", default=None)
    if data is None:
        return None
    if not isinstance(data, dict):
        raise StoreError(f"快照事务日志必须是对象：{root / PENDING_FILE}")
    return data


def _cleanup_staging(root: Path) -> None:
    """清理中断事务留下的暂存目录（链接只删除链接本身，不碰目标）。"""
    try:
        entries = list(root.iterdir())
    except (FileNotFoundError, OSError):
        return
    for entry in entries:
        if not entry.name.startswith(STAGING_PREFIX):
            continue
        if entry.is_symlink() or not entry.is_dir():
            entry.unlink(missing_ok=True)
        else:
            shutil.rmtree(entry, ignore_errors=True)


def finish_pending(directory: Path) -> None:
    """完成上一笔中断的快照 / 回滚事务（持锁写方调用；幂等）。

    事务日志存在时：快照目录已发布 → 补写 history/current（回滚则补写 state/current）；
    未发布 → 撤销日志。日志保证没有半成品：`<n>/state.json` + `diff.json` 在暂存目录
    里写全后才整体改名，读者看到的 `<n>` 永远是完整的。
    """
    directory = Path(directory)
    root = _snapshot_root(directory)
    pending = _read_pending(root)
    if pending is None:
        _cleanup_staging(root)
        return
    op = pending.get("op")
    n = pending.get("n")
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise StoreError(f"快照事务日志非法（n）：{root / PENDING_FILE}")
    snapshot_dir = root / str(n)
    if snapshot_dir.is_symlink() or not snapshot_dir.is_dir():
        # 快照未发布：history/current 从未被该事务修改，撤销即可。
        (root / PENDING_FILE).unlink(missing_ok=True)
        _cleanup_staging(root)
        return
    if op == "snapshot":
        history = pending.get("history")
        if not isinstance(history, list) or any(not isinstance(item, dict) for item in history):
            raise StoreError(f"快照事务日志非法（history）：{root / PENDING_FILE}")
        _save_history(root, history)
        _save_versioned_object(root, CURRENT_FILE, _KIND_CURRENT, {"n": n})
    elif op == "rollback":
        restored = dict(load_snapshot(directory, n))
        restored["status"] = "awaiting_approval"
        save_state(directory, restored)
        _save_versioned_object(root, CURRENT_FILE, _KIND_CURRENT, {"n": n})
    else:
        raise StoreError(f"快照事务日志非法（op）：{op!r}")
    (root / PENDING_FILE).unlink(missing_ok=True)
    _cleanup_staging(root)


def list_snapshots(directory: Path) -> list[int]:
    """已存在的快照编号（升序）。

    只认 `iterations/<n>/` 这样以数字命名的真实目录（不跟随符号链接）；
    目录不存在视为空列表。
    """
    root = _snapshot_root(directory)
    try:
        entries = list(root.iterdir())
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise StoreError(f"快照目录读取失败：{root}（{exc}）") from exc
    numbers: list[int] = []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        if entry.name.isdigit():
            number = int(entry.name)
            if number >= 1 and (entry / STATE_FILE).is_file():
                numbers.append(number)
    return sorted(numbers)


def current_snapshot(directory: Path) -> int | None:
    """当前迭代指针；不存在返回 None。

    有未完成事务时按事务日志给出逻辑视图（快照已发布 → 指向 n），否则读
    `iterations/current.json`。指针只由持锁写方更新；损坏 / 链接即 `StoreError`。
    """
    root = _snapshot_root(directory)
    pending = _read_pending(root)
    if pending is not None:
        n = pending.get("n")
        if (
            isinstance(n, int)
            and not isinstance(n, bool)
            and n >= 1
            and not (root / str(n)).is_symlink()
            and (root / str(n)).is_dir()
        ):
            return n
    raw = _read_json_regular(root / CURRENT_FILE, "current.json", default=None)
    if raw is None:
        return None
    data = _unwrap_versioned(
        raw,
        kind=_KIND_CURRENT,
        expect=dict,
        label="current.json",
        source=root / CURRENT_FILE,
    )
    _validate_semantic_payload(
        _KIND_CURRENT, data, label="current.json", source=root / CURRENT_FILE
    )
    return data["n"]


def load_snapshot(directory: Path, n: int) -> dict[str, Any]:
    """读第 n 轮快照 `iterations/<n>/state.json`；不存在 / 损坏 / 链接抛 `StoreError`。

    兼容 v0 裸对象与 v1 信封（解包 `payload`）。
    """
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise StoreError(f"非法快照编号：{n!r}（需要正整数）")
    snapshot_dir = _snapshot_root(directory) / str(n)
    if snapshot_dir.is_symlink():
        raise StoreError(f"快照目录不得是符号链接：{snapshot_dir}")
    if not snapshot_dir.is_dir():
        raise StoreError(f"快照不存在：{snapshot_dir}")
    state_path = snapshot_dir / STATE_FILE
    raw = _read_json_regular(state_path, "快照 state.json", default=None)
    if raw is None:
        raise StoreError(f"快照 state.json 不存在：{state_path}")
    return _unwrap_versioned(
        raw,
        kind=_KIND_SNAPSHOT_STATE,
        expect=dict,
        label="快照 state.json",
        source=state_path,
    )


def load_history(directory: Path) -> list[dict[str, Any]]:
    """读迭代摘要列表；不存在返回空列表，损坏/未知版本/链接抛错。

    兼容 v0 裸 list 与 v1 信封（解包 `items`）。有未完成快照事务且快照已发布时，
    返回事务日志里的完整索引（读者无需等写方恢复）。
    """
    root = _snapshot_root(directory)
    pending = _read_pending(root)
    if pending is not None and pending.get("op") == "snapshot":
        n = pending.get("n")
        history = pending.get("history")
        if (
            isinstance(n, int)
            and not isinstance(n, bool)
            and n >= 1
            and not (root / str(n)).is_symlink()
            and (root / str(n)).is_dir()
            and isinstance(history, list)
            and all(isinstance(item, dict) for item in history)
        ):
            return history
    raw = _read_json_regular(root / HISTORY_FILE, "history.json", default=[])
    data = _unwrap_versioned(
        raw,
        kind=_KIND_HISTORY,
        expect=list,
        label="history.json",
        source=root / HISTORY_FILE,
    )
    _validate_semantic_payload(
        _KIND_HISTORY, data, label="history.json", source=root / HISTORY_FILE
    )
    return data


#: 缺失键哨兵：区分「键不存在」（diff 记 null）与「键存在且值为 null」。
_MISSING = object()


def _canonical(value: Any) -> str:
    """值的规范化 JSON 文本：键排序、紧凑分隔，用于逐键判等。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def diff_states(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """逐顶层键比较两个 state：`{key: {"from": 旧值|null, "to": 新值|null}}`。

    - 值用规范化 JSON 字符串判等（dict 键顺序不同不算变化）；
    - 新增键 from=null、删除键 to=null；
    - 键存在且值为 null 与键缺失都用 null 表示（与 02-graph 的快照口径一致）。
    """
    changed: dict[str, dict[str, Any]] = {}
    for key in sorted(set(before) | set(after)):
        old = before.get(key, _MISSING)
        new = after.get(key, _MISSING)
        if old is not _MISSING and new is not _MISSING and _canonical(old) == _canonical(new):
            continue
        changed[key] = {
            "from": None if old is _MISSING else old,
            "to": None if new is _MISSING else new,
        }
    return changed


def save_snapshot(
    directory: Path,
    state: Mapping[str, Any],
    *,
    clock: Clock,
    meta: Mapping[str, Any] | None = None,
) -> int:
    """追加一轮快照并返回编号 n（= 已有最大 + 1）。

    `meta` 是下游自定义的摘要字段（如 `review_attempts` / `verdict`），并入
    `history.json` 的条目；`n` / `phase` / `timestamp` 由框架维护，meta 不得覆盖。

    调用方必须持有线程锁（run/resume/node 都在锁内调用）。可恢复提交：

    1. 先把 `state.json` + `diff.json` 写进 `iterations/.staging-<pid>-<seq>/`；
    2. 写事务日志 `.pending.json`（含 n、完整 history、current）；
    3. 暂存目录整体改名成 `iterations/<n>/`（单步原子发布）；
    4. 最后写 `history.json` 与 `current.json`，删除日志。

    任一步失败：`<n>` 要么不存在、要么是完整快照；读者按事务日志看到一致的
    history/current 视图；下一次写方由 `finish_pending` 补完登记。快照一经发布
    不再修改（不可变，rollback 也不删除）。
    """
    directory = Path(directory)
    root = _snapshot_root(directory)
    finish_pending(directory)
    numbers = list_snapshots(directory)
    n = numbers[-1] + 1 if numbers else 1
    staging = root / f"{STAGING_PREFIX}{os.getpid()}-{next(_SNAPSHOT_SEQUENCE)}"
    try:
        staging.mkdir(parents=True)
    except OSError as exc:
        raise StoreError(f"快照暂存目录创建失败：{staging}（{exc}）") from exc

    try:
        payload = dict(state)
        _save_versioned_object(staging, STATE_FILE, _KIND_SNAPSHOT_STATE, payload)
        previous = load_snapshot(directory, n - 1) if n > 1 else {}
        diff = diff_states(previous, payload)
        _save_versioned_object(staging, DIFF_FILE, _KIND_SNAPSHOT_DIFF, diff)
        history = load_history(directory)
        history.append(
            {
                **(dict(meta) if meta else {}),
                "n": n,
                "phase": payload.get("phase"),
                "timestamp": clock.now().isoformat(),
            }
        )
        save_json_atomic(root, PENDING_FILE, {"op": "snapshot", "n": n, "history": history})
        try:
            _replace_with_retry(staging, root / str(n))
        except OSError as exc:
            raise StoreError(f"快照发布失败（可能有读者持有句柄）：{root / str(n)}（{exc}）") from exc
        _fsync_dir(root)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        # 未发布：撤销事务日志（history/current 从未被本事务修改），编号可复用。
        if not (root / str(n)).exists():
            (root / PENDING_FILE).unlink(missing_ok=True)
        raise

    # 已发布：登记索引。失败时日志保留，读者与下一次写方都能恢复出完整视图。
    _save_history(root, history)
    _save_versioned_object(root, CURRENT_FILE, _KIND_CURRENT, {"n": n})
    (root / PENDING_FILE).unlink(missing_ok=True)
    return n


def compare_snapshots(directory: Path, from_n: int, to_n: int) -> dict[str, dict[str, Any]]:
    """对比两轮快照的顶层键差异（纯读，不加锁）。"""
    return diff_states(load_snapshot(directory, from_n), load_snapshot(directory, to_n))


def restore_snapshot(directory: Path, n: int) -> dict[str, Any]:
    """回滚到第 n 轮快照：恢复 state 并把 `status` 置为 `awaiting_approval`。

    调用方必须持有线程锁。可恢复提交：先写回滚事务日志，再写线程 `state.json`
    与 `current.json`，最后删日志；中途失败时读者按日志看到「已回滚到 n」的逻辑
    视图，下一次写方由 `finish_pending` 补完。不删除任何快照。
    """
    directory = Path(directory)
    root = _snapshot_root(directory)
    finish_pending(directory)
    restored = dict(load_snapshot(directory, n))
    restored["status"] = "awaiting_approval"
    save_json_atomic(root, PENDING_FILE, {"op": "rollback", "n": n})
    save_state(directory, restored)
    _save_versioned_object(root, CURRENT_FILE, _KIND_CURRENT, {"n": n})
    (root / PENDING_FILE).unlink(missing_ok=True)
    return restored


def load_effective_state(directory: Path) -> dict[str, Any]:
    """读线程 state 的逻辑视图（纯读）：未完成回滚事务时以目标快照为准。

    `restore_snapshot` 的 state/current 两次写入之间可能中断；读者不应看到
    「state 已回滚而 current 仍旧」的撕裂视图，因此按事务日志返回快照 n 的内容
    （status 置 awaiting_approval）。没有事务时等价于 `load_state`。
    """
    directory = Path(directory)
    root = _snapshot_root(directory)
    pending = _read_pending(root)
    if pending is not None and pending.get("op") == "rollback":
        n = pending.get("n")
        if (
            isinstance(n, int)
            and not isinstance(n, bool)
            and n >= 1
            and not (root / str(n)).is_symlink()
            and (root / str(n)).is_dir()
        ):
            state = dict(load_snapshot(directory, n))
            state["status"] = "awaiting_approval"
            return state
    return load_state(directory)
