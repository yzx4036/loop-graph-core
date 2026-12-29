"""插件生命周期管理、allowlist 控制面与热插拔（ADR 21 §5–§7 / §11）。

核心不变量：

- 静态 / 动态分层：`inspect_path` 只读 AST / manifest，`validate_path` / `enable`
  是从同一份 pinned bytes 编译执行的显式授权动作；
- allowlist（`<home>/<app_dir>/plugins.json`）的 `sha256` 是唯一权威哈希，漂移拒绝；
- 每次加载使用唯一模块名与独立 globals，不 `importlib.reload`；
- manager 持 `threading.RLock` 保护状态字段 / `state_version` / 代际指针 / allowlist 写入；
  动态加载与校验在锁外进行，提交时按 `state_version` 做并发仲裁（`SUPERSEDED`）；
- allowlist 读-改-写（含最终检查+内存提交）经 `allowlist_lock()` 跨进程排他锁
  （`store.thread_lock`，`<home>/<app_dir>/plugins/.lock`）串行化；锁序恒为
  `_plugin_lock -> allowlist_lock -> _lock`，不得在持有 store 线程锁时调用插件控制面；
- `compose_registry` 在锁内一次性取活动代际快照，返回不可变 `NodeRegistrySnapshot`。
"""

from __future__ import annotations

import itertools
import json
import math
import os
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..graph.dag import NodeFactory, NodeRegistry, NodeRegistrySnapshot
from ..observability import safe_count, safe_log, safe_observe, span
from ..redact import redact_secrets
from ..store import (
    LOCK_FILE,
    LockTimeoutError,
    ThreadIdError,
    _safe_app_dir_root,
    thread_lock,
)
from .errors import (
    PluginDisabledError,
    PluginError,
    PluginIntegrityError,
    PluginNotFoundError,
    PluginPathError,
    PluginReloadError,
    PluginSupersededError,
    PluginValidationError,
)
from .loader import (
    LoadedPlugin,
    PluginLoader,
    _probe_builtin_format,
    detect_loader,
)
from .loader import _registered as _registered_loaders
from .manifest import (
    PluginGeneration,
    PluginInfo,
    PluginStatus,
    SyncFailure,
    SyncResult,
    WatchEvent,
    _is_link,
    _PinnedRaw,
    _utc_now,
)

#: allowlist 文件名与结构版本。
ALLOWLIST_FILE = "plugins.json"
ALLOWLIST_VERSION = 1
#: watch 参数范围。
WATCH_INTERVAL_RANGE = (0.1, 60.0)
WATCH_DURATION_RANGE = (0.1, 3600.0)

_GENERATION_COUNTER = itertools.count(1)
_GENERATION_LOCK = threading.Lock()
_ERROR_MESSAGE_LIMIT = 200
#: 同线程重入 allowlist_lock 的深度/锁路径（避免 store.thread_lock 进程内 mutex 自锁）。
_ALLOWLIST_LOCK_TLS = threading.local()


def _next_generation_number() -> int:
    with _GENERATION_LOCK:
        return next(_GENERATION_COUNTER)


def _short_hash(value: str | None) -> str | None:
    return value[:16] if value else value


def _safe_message(exc: BaseException) -> str:
    return redact_secrets(str(exc), limit=_ERROR_MESSAGE_LIMIT)


@dataclass(frozen=True)
class _AllowEntry:
    path: str
    sha256: str
    format: str | None = None


@dataclass
class _Record:
    name: str
    state: str = "disabled"  # disabled|loaded|enabled|reloading|rolled_back
    path: str | None = None
    sha256: str | None = None
    version: str | None = None
    format: str | None = None
    active_generation: PluginGeneration | None = None
    active_sha256: str | None = None
    loaded_at: str | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None
    updated_at: str | None = None
    node_names: tuple[str, ...] = ()
    failed_entry: tuple[str, str] | None = None

    def enabled_flag(self) -> bool:
        if self.state in ("enabled", "reloading"):
            return True
        return self.state == "rolled_back" and self.active_generation is not None

    def to_status(self, state_version: int) -> PluginStatus:
        return PluginStatus(
            name=self.name,
            state=self.state,
            enabled=self.enabled_flag(),
            path=self.path,
            sha256=self.sha256,
            version=self.version,
            state_version=state_version,
            active_sha256=self.active_sha256,
            loaded_at=self.loaded_at,
            last_error_code=self.last_error_code,
            last_error_message=self.last_error_message,
            updated_at=self.updated_at,
        )


_Loaded = LoadedPlugin


_RECORD_MUTABLE_FIELDS: tuple[str, ...] = (
    "state",
    "path",
    "sha256",
    "version",
    "format",
    "active_generation",
    "active_sha256",
    "loaded_at",
    "last_error_code",
    "last_error_message",
    "updated_at",
    "node_names",
    "failed_entry",
)


def _snapshot_record(record: _Record) -> dict[str, Any]:
    return {name: getattr(record, name) for name in _RECORD_MUTABLE_FIELDS}


def _restore_record(record: _Record, snapshot: Mapping[str, Any]) -> None:
    for name, value in snapshot.items():
        setattr(record, name, value)


@dataclass(frozen=True)
class _SyncOutcome:
    result: SyncResult
    changes: tuple[tuple[str, Mapping[str, Any]], ...] = field(default_factory=tuple)


class PluginManager:
    """进程内插件管理器：生命周期、allowlist 同步、热插拔与构图快照。"""

    def __init__(
        self,
        home: Path,
        *,
        app_dir: str = ".loop-graph-core",
        loaders: Sequence[PluginLoader] | None = None,
    ) -> None:
        self._home = Path(home)
        self._app_dir = app_dir
        try:
            self._base_home, self._app_root = _safe_app_dir_root(self._home, app_dir)
        except ThreadIdError as exc:
            raise PluginPathError(f"插件 app_dir 非法：{app_dir!r}（{exc}）") from exc
        self._loaders = _registered_loaders(loaders)
        self._loaders_by_format: dict[str, PluginLoader] = {}
        for loader in self._loaders:
            if loader.format_id in self._loaders_by_format:
                raise PluginValidationError(f"插件 loader 格式标识重复：{loader.format_id!r}")
            self._loaders_by_format[loader.format_id] = loader
        self._lock = threading.RLock()
        self._state_version = 0
        self._records: dict[str, _Record] = {}
        self._reload_locks: dict[str, threading.Lock] = {}
        self._closed = False

    def _loader_for_path(self, path: str | Path) -> PluginLoader:
        return detect_loader(path, loaders=self._loaders)

    def _loader_for_raw(self, raw: _PinnedRaw) -> PluginLoader:
        loader = self._loaders_by_format.get(raw.format)
        if loader is None:
            raise PluginValidationError(f"未知插件格式：{raw.format!r}")
        return loader

    def _loader_for_allow_entry(
        self, entry: _AllowEntry, *, path: str | Path | None = None
    ) -> PluginLoader:
        """按 allowlist 条目分派 loader：有显式 format 用注册表对应 loader，缺失时按路径检测。"""
        del path
        if entry.format is None:
            return self._loader_for_path(entry.path)
        loader = self._loaders_by_format.get(entry.format)
        if loader is None:
            raise PluginValidationError(f"未知插件格式：{entry.format!r}")
        return loader

    def _read_pinned_for_entry(
        self, entry: _AllowEntry, *, path: str | Path | None = None
    ) -> _PinnedRaw:
        """按 allowlist 条目读取 pinned bytes；显式 format 必须与路径/实际内容一致。"""
        target: str | Path = entry.path if path is None else path
        if entry.format is None:
            return self._loader_for_path(target).read_pinned(target)
        loader = self._loader_for_allow_entry(entry, path=target)
        fmt, fmt_error, allow_custom, _unmarked_dir = _probe_builtin_format(target)
        if fmt is not None:
            if fmt != entry.format:
                raise PluginValidationError(
                    f"allowlist 条目 format={entry.format!r} 与路径实际格式 "
                    f"{fmt!r} 不一致：{target}"
                )
        elif fmt_error is not None and not allow_custom:
            # 多入口冲突 / 路径逃逸 / 不存在等硬错误不得被显式 format 的分派掩盖。
            raise fmt_error
        raw = loader.read_pinned(target)
        if raw.format != entry.format:
            raise PluginValidationError(
                f"allowlist 条目 format={entry.format!r} 与读取到的插件格式 "
                f"{raw.format!r} 不一致：{target}"
            )
        return raw

    # --- 公共读取 API --------------------------------------------------------

    def status(self, name: str) -> PluginStatus:
        """返回插件当前运行时状态；名字不存在抛 `PluginNotFoundError`。"""
        if not isinstance(name, str) or not name:
            raise PluginValidationError(f"插件名必须是非空字符串：{name!r}")
        with self._lock:
            record = self._records.get(name)
            if record is not None:
                return record.to_status(self._state_version)
            version = self._state_version
        with self.allowlist_lock():
            allow = self._read_allowlist()
        entry = allow.get(name)
        if entry is None:
            raise PluginNotFoundError(f"插件不存在：{name!r}")
        return PluginStatus(
            name=name,
            state="disabled",
            enabled=False,
            path=entry.path,
            sha256=entry.sha256,
            state_version=version,
        )

    def inspect_path(self, path: str | Path) -> PluginInfo:
        """静态读 AST / manifest / 声明式结构（不执行插件代码），返回 `PluginInfo`。"""
        with span("plugin.inspect"):
            loader = self._loader_for_path(path)
            raw = loader.read_pinned(path)
            return loader.inspect(raw)

    def validate_path(self, path: str | Path) -> PluginInfo:
        """静态检查后从 pinned bytes 动态校验（声明式仅构建工厂，不执行代码），返回 `dynamic_validated=True`。"""
        with span("plugin.validate"):
            loader = self._loader_for_path(path)
            raw = loader.read_pinned(path)
            loaded = self._load_from_raw(raw, expected_sha=None, expected_name=None)
            safe_count(
                "plugin.lifecycle",
                1,
                event="validate",
                result="ok",
                plugin=loaded.info.name,
                sha256=_short_hash(loaded.sha256),
            )
            return loaded.info

    # --- allowlist 控制面 ----------------------------------------------------

    def allowlist_lock(self) -> AbstractContextManager[None]:
        """跨进程 allowlist 排他锁上下文管理器（`<home>/<app_dir>/plugins/.lock`）。

        使用 `store.thread_lock`（进程内 mutex + OS 文件锁）串行化 allowlist 的
        「读磁盘 → 判定 → 写磁盘 → 提交内存」；跨进程 CLI 阻塞等待同一锁路径。
        锁目录/锁文件拒绝符号链接；超时转为 `PluginReloadError(RELOAD_FAILED)`。
        锁序：`_plugin_lock -> allowlist_lock -> self._lock`；不得在持有
        `store.thread_lock` 时调用插件控制面 API，也不得持本锁再等待 `_plugin_lock`。
        """

        @contextmanager
        def _lock() -> Iterator[None]:
            try:
                _base, root = _safe_app_dir_root(self._home, self._app_dir)
            except ThreadIdError as exc:
                raise PluginPathError(f"插件 app_dir 非法：{self._app_dir!r}（{exc}）") from exc
            lock_dir = root / "plugins"
            if _is_link(lock_dir):
                raise PluginPathError(f"插件锁目录不得是符号链接：{lock_dir}")
            try:
                resolved = lock_dir.resolve()
            except (OSError, RuntimeError) as exc:
                raise PluginPathError(f"插件锁目录无法解析：{lock_dir}（{exc}）") from exc
            if resolved != lock_dir or not resolved.is_relative_to(root):
                raise PluginPathError(f"插件锁目录含符号链接或逃逸 home：{lock_dir} -> {resolved}")
            lock_file = lock_dir / LOCK_FILE
            if _is_link(lock_file):
                raise PluginPathError(f"插件锁文件不得是符号链接：{lock_file}")
            # 同一线程嵌套调用（如 CLI status 包住 manager.status）须可重入：
            # store.thread_lock 的进程内 mutex 非可重入，直接嵌套会自锁超时。
            tls = _ALLOWLIST_LOCK_TLS
            depth = getattr(tls, "depth", 0)
            owner = getattr(tls, "owner", None)
            if depth > 0 and owner == lock_dir:
                tls.depth = depth + 1
                try:
                    yield
                finally:
                    tls.depth -= 1
                return
            entered = False
            try:
                with thread_lock(lock_dir):
                    entered = True
                    tls.depth = 1
                    tls.owner = lock_dir
                    try:
                        yield
                    finally:
                        tls.depth = 0
                        tls.owner = None
            except LockTimeoutError as exc:
                if entered:
                    raise
                raise PluginReloadError(
                    f"等待 allowlist 跨进程锁超时：{lock_file}（{exc}）",
                    details={"stage": "allowlist_lock"},
                ) from exc

        return _lock()

    def _allowlist_paths(self) -> tuple[Path, Path]:
        try:
            _base, root = _safe_app_dir_root(self._home, self._app_dir)
        except ThreadIdError as exc:
            raise PluginPathError(f"插件 app_dir 非法：{self._app_dir!r}（{exc}）") from exc
        target = root / ALLOWLIST_FILE
        if _is_link(target):
            raise PluginPathError(f"allowlist 不得是符号链接：{target}")
        return root, target

    def _read_allowlist(self) -> dict[str, _AllowEntry]:
        _root, target = self._allowlist_paths()
        if not target.exists():
            return {}
        try:
            pre = os.lstat(target)
        except OSError as exc:
            raise PluginValidationError(f"allowlist 不可读：{target}（{exc}）") from exc
        if _is_link(target):
            raise PluginPathError(f"allowlist 不得是符号链接：{target}")
        try:
            data = target.read_bytes()
        except FileNotFoundError as exc:
            raise PluginIntegrityError("读取 allowlist 时文件消失（漂移）") from exc
        except OSError as exc:
            raise PluginValidationError(f"allowlist 不可读：{target}（{exc}）") from exc
        try:
            post = os.lstat(target)
        except OSError as exc:
            raise PluginIntegrityError(f"读取 allowlist 时路径漂移：{exc}") from exc
        if _is_link(target) or (
            pre.st_dev,
            pre.st_ino,
            pre.st_size,
            pre.st_mtime_ns,
        ) != (post.st_dev, post.st_ino, post.st_size, post.st_mtime_ns):
            raise PluginIntegrityError("读取 allowlist 期间文件发生漂移")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PluginValidationError(f"allowlist 不是合法 UTF-8：{exc}") from exc
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PluginValidationError(f"allowlist 不是合法 JSON：{exc.msg}") from exc
        if not isinstance(payload, dict):
            raise PluginValidationError("allowlist 顶层必须是对象")
        version = payload.get("version")
        if isinstance(version, bool) or version != ALLOWLIST_VERSION:
            raise PluginValidationError(f"allowlist version 必须为 {ALLOWLIST_VERSION}：{version!r}")
        raw_enabled = payload.get("enabled")
        if not isinstance(raw_enabled, dict):
            raise PluginValidationError("allowlist.enabled 必须是对象")
        entries: dict[str, _AllowEntry] = {}
        for name, item in raw_enabled.items():
            if not isinstance(name, str) or not name:
                raise PluginValidationError(f"allowlist 插件名非法：{name!r}")
            if not isinstance(item, dict):
                raise PluginValidationError(f"allowlist 条目必须是对象：{name!r}")
            path = item.get("path")
            sha = item.get("sha256")
            fmt = item.get("format")
            if not isinstance(path, str) or not path:
                raise PluginValidationError(f"allowlist 条目 path 必须是非空字符串：{name!r}")
            if not isinstance(sha, str) or not _is_sha256(sha):
                raise PluginValidationError(f"allowlist 条目 sha256 必须是 64 位小写十六进制：{name!r}")
            if fmt is not None and (not isinstance(fmt, str) or not fmt):
                raise PluginValidationError(f"allowlist 条目 format 必须是非空字符串：{name!r}")
            entries[name] = _AllowEntry(path=path, sha256=sha, format=fmt)
        return entries

    def _write_allowlist(self, entries: Mapping[str, _AllowEntry]) -> None:
        root, target = self._allowlist_paths()
        try:
            root.mkdir(parents=True, exist_ok=True)
            _base, verified = _safe_app_dir_root(self._home, self._app_dir)
        except (OSError, ThreadIdError) as exc:
            raise PluginReloadError(f"allowlist 目录不可写：{root}（{exc}）") from exc
        if verified != root or _is_link(root):
            raise PluginPathError(f"allowlist 目录校验失败：{root}")
        if _is_link(target):
            raise PluginPathError(f"allowlist 不得是符号链接：{target}")
        enabled_entries: dict[str, dict[str, str]] = {}
        for name in sorted(entries):
            entry = entries[name]
            item: dict[str, str] = {"path": entry.path, "sha256": entry.sha256}
            if entry.format is not None:
                item["format"] = entry.format
            enabled_entries[name] = item
        payload = {
            "version": ALLOWLIST_VERSION,
            "enabled": enabled_entries,
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix=".plugins-", suffix=".tmp", dir=str(root))
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            if _is_link(target):
                raise PluginPathError(f"allowlist 不得是符号链接：{target}")
            os.replace(tmp_path, target)
            tmp_path = None
        except PluginError:
            raise
        except OSError as exc:
            raise PluginReloadError(f"allowlist 写入失败：{target}（{exc}）") from exc
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _capture_allowlist_bytes(self) -> tuple[Path | None, bytes | None]:
        """写盘前捕获 allowlist 原始字节，供内存提交失败时 best-effort 回滚。"""
        try:
            _root, target = self._allowlist_paths()
        except PluginError:
            return None, None
        try:
            data = target.read_bytes() if target.exists() else None
        except OSError:
            return target, None
        return target, data

    def _restore_allowlist_bytes(self, target: Path | None, data: bytes | None) -> None:
        """best-effort 恢复旧 allowlist 字节（内存提交阶段失败回滚用）。"""
        if target is None or data is None:
            return
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                prefix=".plugins-", suffix=".tmp", dir=str(target.parent)
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
            tmp_path = None
        except OSError:
            safe_log(
                "warning",
                "plugin.reload.allowlist_restore_failed",
                target=str(target),
            )
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    # --- 动态加载 ------------------------------------------------------------

    def _load_from_raw(
        self,
        raw: _PinnedRaw,
        *,
        expected_sha: str | None,
        expected_name: str | None,
    ) -> _Loaded:
        loader = self._loader_for_raw(raw)
        started = time.perf_counter()
        loaded = loader.load(raw, expected_name=expected_name, expected_sha=expected_sha)
        elapsed = time.perf_counter() - started
        safe_observe("plugin.load_seconds", elapsed, stage="import")
        return loaded

    # --- 生命周期操作 --------------------------------------------------------

    def enable(self, name: str, path: str | Path, *, refresh: bool = False) -> PluginStatus:
        """显式授权启用：pinned 读取 → 静态/动态校验 → 写 allowlist → 提交新代际。"""
        if not isinstance(name, str) or not name:
            raise PluginValidationError(f"插件名必须是非空字符串：{name!r}")
        with span("plugin.enable", plugin=name):
            started = time.perf_counter()
            try:
                # 哈希优先：先读 pinned raw bytes 并在 allowlist 锁内比对已有 pinned 哈希，
                # 漂移时立刻 INTEGRITY，不解析/执行 manifest 或插件代码。
                loader = self._loader_for_path(path)
                raw = loader.read_pinned(path)
                with self.allowlist_lock():
                    allow = self._read_allowlist()
                    existing = allow.get(name)
                    if existing is not None and existing.format is not None:
                        if existing.format not in self._loaders_by_format:
                            raise PluginValidationError(
                                f"allowlist 条目 format 未注册：{existing.format!r}"
                            )
                        if existing.format != raw.format:
                            raise PluginValidationError(
                                f"allowlist 条目 format={existing.format!r} 与实际插件格式 "
                                f"{raw.format!r} 不一致：{name!r}"
                            )
                    if existing is not None and existing.sha256 != raw.sha256 and not refresh:
                        raise PluginIntegrityError(
                            f"插件 {name!r} 内容哈希与 allowlist 不一致；需显式 refresh 重新固化",
                            details={
                                "expected_sha256": existing.sha256,
                                "actual_sha256": raw.sha256,
                            },
                        )
                loaded = self._load_from_raw(
                    raw, expected_sha=None, expected_name=name
                )
            except PluginError as exc:
                self._observe_failure("enable", name, exc.code, None)
                raise

            with self.allowlist_lock(), self._lock:
                allow = self._read_allowlist()
                existing = allow.get(name)
                if existing is not None and existing.format is not None:
                    if existing.format not in self._loaders_by_format:
                        format_error = PluginValidationError(
                            f"allowlist 条目 format 未注册：{existing.format!r}"
                        )
                        self._observe_failure("enable", name, format_error.code, None)
                        raise format_error
                    if existing.format != loaded.format:
                        format_error = PluginValidationError(
                            f"allowlist 条目 format={existing.format!r} 与实际插件格式 "
                            f"{loaded.format!r} 不一致：{name!r}"
                        )
                        self._observe_failure("enable", name, format_error.code, None)
                        raise format_error
                if existing is not None and existing.sha256 != loaded.sha256 and not refresh:
                    integrity_error = PluginIntegrityError(
                        f"插件 {name!r} 内容哈希与 allowlist 不一致；需显式 refresh 重新固化",
                        details={
                            "expected_sha256": existing.sha256,
                            "actual_sha256": loaded.sha256,
                        },
                    )
                    self._observe_failure("enable", name, integrity_error.code, None)
                    raise integrity_error
                entries = dict(allow)
                entries[name] = _AllowEntry(
                    path=str(loaded.root), sha256=loaded.sha256, format=loaded.format
                )
                self._write_allowlist(entries)
                record = self._records.get(name) or _Record(name=name)
                now = _utc_now()
                record.state = "enabled"
                record.path = str(loaded.root)
                record.sha256 = loaded.sha256
                record.version = loaded.version
                record.format = loaded.format
                record.active_generation = loaded.generation
                record.active_sha256 = loaded.sha256
                record.loaded_at = loaded.generation.loaded_at
                record.last_error_code = None
                record.last_error_message = None
                record.updated_at = now
                record.node_names = loaded.node_names
                record.failed_entry = None
                self._records[name] = record
                self._state_version += 1
                status = record.to_status(self._state_version)
            elapsed = time.perf_counter() - started
            safe_observe("plugin.load_seconds", elapsed, stage="enable")
            self._observe_success("enable", name, loaded.sha256)
            return status

    def disable(self, name: str) -> PluginStatus:
        """停用插件：移除 allowlist 条目并提交 `disabled`（不碰在途线程与已编译图）。"""
        if not isinstance(name, str) or not name:
            raise PluginValidationError(f"插件名必须是非空字符串：{name!r}")
        with span("plugin.disable", plugin=name):
            with self.allowlist_lock(), self._lock:
                allow = self._read_allowlist()
                entry = allow.get(name)
                record = self._records.get(name)
                if record is None and entry is None:
                    not_found = PluginNotFoundError(f"插件不存在：{name!r}")
                    self._observe_failure("disable", name, not_found.code, None)
                    raise not_found
                if record is not None and record.state == "disabled" and entry is None:
                    return record.to_status(self._state_version)
                if entry is not None:
                    entries = dict(allow)
                    del entries[name]
                    self._write_allowlist(entries)
                if record is None:
                    record = _Record(name=name)
                    if entry is not None:
                        record.path = entry.path
                        record.sha256 = entry.sha256
                    self._records[name] = record
                now = _utc_now()
                record.state = "disabled"
                record.active_generation = None
                record.active_sha256 = None
                record.last_error_code = None
                record.last_error_message = None
                record.failed_entry = None
                record.updated_at = now
                self._state_version += 1
                status = record.to_status(self._state_version)
            self._observe_success("disable", name, None)
            return status

    def _plugin_lock(self, name: str) -> threading.Lock:
        with self._lock:
            lock = self._reload_locks.get(name)
            if lock is None:
                lock = threading.Lock()
                self._reload_locks[name] = lock
            return lock

    def reload(self, name: str, *, path: str | Path | None = None) -> PluginStatus:
        """热更新插件：锁外 pinned 加载校验 + 锁内 `state_version` 仲裁提交/回滚。"""
        if not isinstance(name, str) or not name:
            raise PluginValidationError(f"插件名必须是非空字符串：{name!r}")
        with span("plugin.reload", plugin=name):
            plugin_lock = self._plugin_lock(name)
            with plugin_lock:
                with self.allowlist_lock(), self._lock:
                    record = self._records.get(name)
                    if record is None:
                        try:
                            allow_probe = self._read_allowlist()
                        except PluginError:
                            allow_probe = {}
                        if name in allow_probe:
                            raise PluginDisabledError(
                                f"插件 {name!r} 尚未加载生效，请先 enable 或 sync_from_disk"
                            )
                        raise PluginNotFoundError(f"插件不存在：{name!r}")
                    if record.state in ("disabled", "loaded"):
                        raise PluginDisabledError(f"插件 {name!r} 未启用，无法 reload")
                    allow = self._read_allowlist()
                    entry = allow.get(name)
                    pinned_sha = entry.sha256 if entry is not None else record.sha256
                    if pinned_sha is None:
                        raise PluginDisabledError(f"插件 {name!r} 没有 allowlist pinned 哈希")
                    start_version = self._state_version
                    record_snapshot = _snapshot_record(record)
                    initial_entry = entry
                    raw_target = (
                        path if path is not None else (record.path or (entry.path if entry else None))
                    )
                    if raw_target is None:
                        raise PluginNotFoundError(f"插件 {name!r} 缺少可加载路径")
                    target_path: str | Path = raw_target
                    entry_for_read = (
                        entry
                        if entry is not None
                        else _AllowEntry(
                            path=str(target_path),
                            sha256=pinned_sha,
                            format=record.format,
                        )
                    )
                    record.state = "reloading"
                    record.updated_at = _utc_now()
                    record.failed_entry = None

                started = time.perf_counter()
                loaded: _Loaded | None = None
                error: PluginError | None = None
                try:
                    # 哈希优先：先读 raw bytes，在 `_load_from_raw` 内核对 expected_sha，
                    # 漂移即 INTEGRITY；manifest 解析只发生在哈希匹配之后。
                    raw = self._read_pinned_for_entry(entry_for_read, path=target_path)
                    loaded = self._load_from_raw(
                        raw, expected_sha=pinned_sha, expected_name=name
                    )
                except PluginError as exc:
                    error = exc
                except BaseException as exc:
                    if isinstance(exc, (KeyboardInterrupt, GeneratorExit)):
                        raise
                    error = PluginReloadError(
                        f"reload 加载失败：{type(exc).__name__}: {_safe_message(exc)}",
                        details={"stage": "reload"},
                    )

                if error is not None:
                    self._commit_reload_failure(
                        name,
                        start_version=start_version,
                        error=error,
                        pinned_sha=pinned_sha,
                        target_path=target_path,
                        expected_entry=initial_entry,
                        record_snapshot=record_snapshot,
                    )
                    elapsed = time.perf_counter() - started
                    safe_observe("plugin.load_seconds", elapsed, stage="reload")
                    raise error

                assert loaded is not None
                with self.allowlist_lock(), self._lock:
                    current = self._records.get(name)
                    if (
                        self._state_version != start_version
                        or current is None
                        or current.state != "reloading"
                    ):
                        superseded = PluginSupersededError(
                            f"插件 {name!r} 的 reload 被更新的状态操作抢占，新代际已丢弃",
                            details={
                                "state": current.state if current is not None else "missing",
                                "state_version": self._state_version,
                                "active_sha256": current.active_sha256 if current is not None else None,
                            },
                        )
                        self._observe_failure(
                            "reload", name, superseded.code, loaded.sha256
                        )
                        raise superseded
                    # 最终检查+写盘+内存提交在跨进程 allowlist 锁内完成。
                    try:
                        allow_now = self._read_allowlist()
                    except PluginError as exc:
                        _restore_record(current, record_snapshot)
                        self._observe_failure("reload", name, exc.code, loaded.sha256)
                        raise
                    current_entry = allow_now.get(name)
                    if current_entry is None:
                        # 外部 CLI 在加载期间移除条目：不提交新代际，直接落 disabled。
                        self._disable_removed_record_locked(name)
                        superseded = PluginSupersededError(
                            f"插件 {name!r} 的 allowlist 条目已被移除（外部停用），新代际已丢弃",
                            details={
                                "state": current.state,
                                "state_version": self._state_version,
                                "active_sha256": current.active_sha256,
                            },
                        )
                        self._observe_failure(
                            "reload", name, superseded.code, loaded.sha256
                        )
                        raise superseded
                    if current_entry.sha256 != pinned_sha or (
                        initial_entry is not None and current_entry != initial_entry
                    ):
                        # allowlist 条目在加载期间被他人改写：丢弃新代际并恢复旧内存状态。
                        _restore_record(current, record_snapshot)
                        superseded = PluginSupersededError(
                            f"插件 {name!r} 的 allowlist 条目在加载期间发生变更，新代际已丢弃",
                            details={
                                "state": current.state,
                                "state_version": self._state_version,
                                "active_sha256": current.active_sha256,
                            },
                        )
                        self._observe_failure(
                            "reload", name, superseded.code, loaded.sha256
                        )
                        raise superseded
                    # 原子提交：先完成必要的 allowlist 写入（内存状态保持旧值直到写盘成功）。
                    allow_rewrite: tuple[Path | None, bytes | None] | None = None
                    desired_entry = _AllowEntry(
                        path=str(loaded.root),
                        sha256=pinned_sha,
                        format=current_entry.format,
                    )
                    if current_entry != desired_entry:
                        allow_target, old_allow_bytes = self._capture_allowlist_bytes()
                        entries_now = dict(allow_now)
                        entries_now[name] = desired_entry
                        try:
                            self._write_allowlist(entries_now)
                        except BaseException as exc:
                            _restore_record(current, record_snapshot)
                            if isinstance(exc, PluginError):
                                self._observe_failure("reload", name, exc.code, loaded.sha256)
                            raise
                        allow_rewrite = (allow_target, old_allow_bytes)
                    try:
                        now = _utc_now()
                        current.state = "enabled"
                        current.path = str(loaded.root)
                        current.sha256 = pinned_sha
                        current.version = loaded.version
                        current.format = desired_entry.format
                        current.active_generation = loaded.generation
                        current.active_sha256 = loaded.sha256
                        current.loaded_at = loaded.generation.loaded_at
                        current.last_error_code = None
                        current.last_error_message = None
                        current.updated_at = now
                        current.node_names = loaded.node_names
                        current.failed_entry = None
                        self._state_version += 1
                        status = current.to_status(self._state_version)
                    except BaseException:
                        if allow_rewrite is not None:
                            self._restore_allowlist_bytes(*allow_rewrite)
                        _restore_record(current, record_snapshot)
                        raise
                elapsed = time.perf_counter() - started
                safe_observe("plugin.load_seconds", elapsed, stage="reload")
                self._observe_success("reload", name, loaded.sha256)
                return status

    def _commit_reload_failure(
        self,
        name: str,
        *,
        start_version: int,
        error: PluginError,
        pinned_sha: str,
        target_path: str | Path,
        expected_entry: _AllowEntry | None = None,
        record_snapshot: Mapping[str, Any] | None = None,
    ) -> None:
        """reload 失败提交：版本已变则 SUPERSEDED；否则回滚并保留旧活动代际。"""
        with self.allowlist_lock(), self._lock:
            record = self._records.get(name)
            if (
                self._state_version != start_version
                or record is None
                or record.state != "reloading"
            ):
                superseded = PluginSupersededError(
                    f"插件 {name!r} 的 reload 被更新的状态操作抢占，新代际已丢弃",
                    details={
                        "state": record.state if record is not None else "missing",
                        "state_version": self._state_version,
                        "active_sha256": record.active_sha256 if record is not None else None,
                    },
                )
                self._observe_failure("reload", name, superseded.code, None)
                raise superseded from error
            if expected_entry is not None and record_snapshot is not None:
                try:
                    allow_now: dict[str, _AllowEntry] | None = self._read_allowlist()
                except PluginError:
                    allow_now = None
                if allow_now is not None:
                    current_entry = allow_now.get(name)
                    if current_entry is None:
                        self._disable_removed_record_locked(name)
                        superseded = PluginSupersededError(
                            f"插件 {name!r} 的 allowlist 条目已被移除（外部停用），reload 结果已丢弃",
                            details={
                                "state": record.state,
                                "state_version": self._state_version,
                                "active_sha256": record.active_sha256,
                            },
                        )
                        self._observe_failure(
                            "reload", name, superseded.code, None
                        )
                        raise superseded from error
                    if current_entry != expected_entry:
                        _restore_record(record, record_snapshot)
                        superseded = PluginSupersededError(
                            f"插件 {name!r} 的 allowlist 条目在加载期间发生变更，reload 结果已丢弃",
                            details={
                                "state": record.state,
                                "state_version": self._state_version,
                                "active_sha256": record.active_sha256,
                            },
                        )
                        self._observe_failure(
                            "reload", name, superseded.code, None
                        )
                        raise superseded from error
            now = _utc_now()
            record.state = "rolled_back"
            record.sha256 = pinned_sha
            record.path = str(target_path)
            if expected_entry is not None:
                record.format = expected_entry.format
            record.last_error_code = error.code
            record.last_error_message = _safe_message(error)
            record.failed_entry = (str(target_path), pinned_sha)
            record.updated_at = now
            self._state_version += 1
            state_version = self._state_version
            try:
                merged_details = dict(error.details)
                merged_details.update(
                    {
                        "state": record.state,
                        "state_version": state_version,
                        "active_sha256": record.active_sha256,
                    }
                )
                error.details = MappingProxyType(merged_details)
            except Exception:  # noqa: BLE001 - 诊断附加失败不影响根因错误
                safe_log("warning", "plugin.reload.details_attach_failed", plugin=name)
        self._observe_failure("reload", name, error.code, pinned_sha)

    # --- 同步与 watch --------------------------------------------------------

    def sync_from_disk(self) -> SyncResult:
        """把磁盘 allowlist 变化应用到本进程内存（disable / enable / reload）。"""
        with span("plugin.sync"):
            outcome = self._sync_from_disk()
            return outcome.result

    def _current_allowlist_entry(self, name: str) -> tuple[bool, _AllowEntry | None]:
        """静态重读磁盘 allowlist：返回 `(是否可读, 当前条目)`（调用方负责锁序）。"""
        try:
            current = self._read_allowlist()
        except PluginError:
            return False, None
        return True, current.get(name)

    def _disable_removed_record_locked(
        self, name: str
    ) -> tuple[str, Mapping[str, Any]] | None:
        """锁内提交因磁盘 allowlist 移除而失效的记录为 disabled。"""
        record = self._records.get(name)
        if record is None or record.state in ("disabled", "loaded"):
            return None
        record.state = "disabled"
        record.active_generation = None
        record.active_sha256 = None
        record.last_error_code = None
        record.last_error_message = None
        record.failed_entry = None
        record.updated_at = _utc_now()
        self._state_version += 1
        return (
            "disabled",
            {
                "plugin": name,
                "state": record.state,
                "state_version": self._state_version,
            },
        )

    def _sync_from_disk(self) -> _SyncOutcome:
        applied: list[str] = []
        skipped: list[str] = []
        failures: list[SyncFailure] = []
        changes: list[tuple[str, Mapping[str, Any]]] = []

        with self._lock:
            snapshot_version = self._state_version
        with self.allowlist_lock():
            allow = self._read_allowlist()

        def commit_failure(
            name: str,
            entry: _AllowEntry,
            error: PluginError,
            *,
            start_version: int,
            had_active: bool,
            record_snapshot: Mapping[str, Any] | None,
        ) -> None:
            failure, change, abandoned = self._commit_sync_failure(
                name,
                entry=entry,
                start_version=start_version,
                error=error,
                had_active=had_active,
                record_snapshot=record_snapshot,
            )
            if abandoned:
                if change is not None:
                    applied.append(name)
                    changes.append(change)
                    self._observe_sync_change("disable", name)
                skipped.append(name)
                return
            if failure is not None:
                failures.append(failure)
            if change is not None:
                changes.append(change)

        # 1) 磁盘 allowlist 已移除的插件 -> 提交 disabled（不影响在途线程/已编译图）。
        # 提交前在锁内核对快照起始 state_version；若被并发 enable 等改写则丢弃旧移除结果并重读磁盘。
        reattempts = 0
        while True:
            with self._lock:
                record_names = list(self._records)
            stale = False
            expected_version = snapshot_version
            for name in record_names:
                if name in allow:
                    continue
                with self.allowlist_lock(), self._lock:
                    record = self._records.get(name)
                    if record is None or record.state in ("disabled", "loaded"):
                        continue
                    # 跨进程锁内重读磁盘：外部 CLI 新增/恢复条目时快照已过时，不得停用。
                    readable, current_entry = self._current_allowlist_entry(name)
                    if not readable or current_entry is not None:
                        continue
                    if self._state_version != expected_version:
                        stale = True
                        break
                    record.state = "disabled"
                    record.active_generation = None
                    record.active_sha256 = None
                    record.last_error_code = None
                    record.last_error_message = None
                    record.failed_entry = None
                    record.updated_at = _utc_now()
                    self._state_version += 1
                    expected_version = self._state_version
                    version = self._state_version
                    applied.append(name)
                    changes.append(
                        (
                            "disabled",
                            {"plugin": name, "state": record.state, "state_version": version},
                        )
                    )
                self._observe_sync_change("disable", name)
            if not stale:
                break
            reattempts += 1
            with self._lock:
                snapshot_version = self._state_version
            with self.allowlist_lock():
                allow = self._read_allowlist()
            if reattempts >= 8:
                break

        # 2) 磁盘 allowlist 中的每个条目。
        for name in sorted(allow):
            entry = allow[name]
            plugin_lock = self._plugin_lock(name)
            with plugin_lock:
                skip_candidate = False
                record_snapshot: dict[str, Any] | None = None
                stale_entry = False
                initial_disable: tuple[str, Mapping[str, Any]] | None = None
                start_version = 0
                had_active = False
                with self.allowlist_lock(), self._lock:
                    readable, current_entry = self._current_allowlist_entry(name)
                    if not readable or current_entry != entry:
                        # 旧快照条目已从磁盘消失或变化：放弃旧快照处理，绝不加载/重新启用。
                        stale_entry = True
                        if readable and current_entry is None:
                            initial_disable = self._disable_removed_record_locked(name)
                    else:
                        record = self._records.get(name)
                        metadata_match = (
                            record is not None
                            and record.state == "enabled"
                            and record.active_generation is not None
                            and record.active_sha256 == entry.sha256
                            and record.sha256 == entry.sha256
                            and record.path == entry.path
                            and record.format == entry.format
                        )
                        if (
                            record is not None
                            and record.state == "rolled_back"
                            and record.failed_entry == (entry.path, entry.sha256)
                            and record.format == entry.format
                        ):
                            skipped.append(name)
                            continue
                        start_version = self._state_version
                        had_active = bool(
                            record is not None and record.active_generation is not None
                        )
                        if metadata_match:
                            # allowlist 未变：仍需核对磁盘内容哈希（校验漂移是致命 INTEGRITY）。
                            skip_candidate = True
                        elif record is not None and record.state in (
                            "enabled",
                            "rolled_back",
                            "reloading",
                        ):
                            record_snapshot = _snapshot_record(record)
                            record.state = "reloading"
                            record.updated_at = _utc_now()
                if stale_entry:
                    if initial_disable is not None:
                        applied.append(name)
                        changes.append(initial_disable)
                        self._observe_sync_change("disable", name)
                    skipped.append(name)
                    continue

                read_error: PluginError | None = None
                raw: _PinnedRaw | None = None
                try:
                    raw = self._read_pinned_for_entry(entry)
                except PluginError as exc:
                    read_error = exc
                except BaseException as exc:
                    if isinstance(exc, (KeyboardInterrupt, GeneratorExit)):
                        raise
                    read_error = PluginReloadError(
                        f"同步读取插件失败：{type(exc).__name__}: {_safe_message(exc)}",
                        details={"stage": "sync"},
                    )

                abandoned = False
                abandon_disable: tuple[str, Mapping[str, Any]] | None = None
                with self.allowlist_lock(), self._lock:
                    readable, current_entry = self._current_allowlist_entry(name)
                    if (
                        self._state_version != start_version
                        or not readable
                        or current_entry != entry
                    ):
                        abandoned = True
                        if readable and current_entry is None:
                            if self._state_version == start_version:
                                abandon_disable = self._disable_removed_record_locked(name)
                        elif record_snapshot is not None:
                            current_record = self._records.get(name)
                            if (
                                current_record is not None
                                and current_record.state == "reloading"
                            ):
                                _restore_record(current_record, record_snapshot)
                if abandoned:
                    if abandon_disable is not None:
                        applied.append(name)
                        changes.append(abandon_disable)
                        self._observe_sync_change("disable", name)
                    skipped.append(name)
                    continue

                if (
                    read_error is None
                    and skip_candidate
                    and raw is not None
                    and raw.sha256 == entry.sha256
                ):
                    skipped.append(name)
                    continue

                if read_error is not None:
                    commit_failure(
                        name,
                        entry,
                        read_error,
                        start_version=start_version,
                        had_active=had_active,
                        record_snapshot=record_snapshot,
                    )
                    continue

                assert raw is not None
                try:
                    loaded = self._load_from_raw(
                        raw, expected_sha=entry.sha256, expected_name=name
                    )
                except PluginError as exc:
                    commit_failure(
                        name,
                        entry,
                        exc,
                        start_version=start_version,
                        had_active=had_active,
                        record_snapshot=record_snapshot,
                    )
                    continue
                except BaseException as exc:
                    if isinstance(exc, (KeyboardInterrupt, GeneratorExit)):
                        raise
                    wrapped = PluginReloadError(
                        f"同步加载插件失败：{type(exc).__name__}: {_safe_message(exc)}",
                        details={"stage": "sync"},
                    )
                    commit_failure(
                        name,
                        entry,
                        wrapped,
                        start_version=start_version,
                        had_active=had_active,
                        record_snapshot=record_snapshot,
                    )
                    continue

                abandoned = False
                commit_disable: tuple[str, Mapping[str, Any]] | None = None
                with self.allowlist_lock(), self._lock:
                    if self._state_version != start_version:
                        failures.append(
                            SyncFailure(
                                plugin=name,
                                code="SUPERSEDED",
                                message="sync 提交时 state_version 已变化，新代际被丢弃",
                            )
                        )
                        self._observe_failure("sync", name, "SUPERSEDED", loaded.sha256)
                        continue
                    readable, current_entry = self._current_allowlist_entry(name)
                    if not readable or current_entry != entry:
                        abandoned = True
                        if readable and current_entry is None:
                            commit_disable = self._disable_removed_record_locked(name)
                        elif record_snapshot is not None:
                            current_record = self._records.get(name)
                            if (
                                current_record is not None
                                and current_record.state == "reloading"
                            ):
                                _restore_record(current_record, record_snapshot)
                    else:
                        record = self._records.get(name)
                        if record is None:
                            record = _Record(name=name)
                            self._records[name] = record
                        now = _utc_now()
                        record.state = "enabled"
                        record.path = str(loaded.root)
                        record.sha256 = entry.sha256
                        record.version = loaded.version
                        record.format = entry.format
                        record.active_generation = loaded.generation
                        record.active_sha256 = loaded.sha256
                        record.loaded_at = loaded.generation.loaded_at
                        record.last_error_code = None
                        record.last_error_message = None
                        record.updated_at = now
                        record.node_names = loaded.node_names
                        record.failed_entry = None
                        self._state_version += 1
                        version = self._state_version
                        applied.append(name)
                        event_fields: dict[str, Any] = {
                            "plugin": name,
                            "state": record.state,
                            "sha256": loaded.sha256,
                            "state_version": version,
                        }
                        if had_active:
                            # 已有活动代际被新代际替换：reloaded。
                            changes.append(("reloaded", event_fields))
                        else:
                            changes.append(("loaded", event_fields))
                            changes.append(("enabled", event_fields))
                if abandoned:
                    if commit_disable is not None:
                        applied.append(name)
                        changes.append(commit_disable)
                        self._observe_sync_change("disable", name)
                    skipped.append(name)
                    continue

        result = SyncResult(
            applied=tuple(applied),
            skipped=tuple(skipped),
            failures=tuple(failures),
        )
        safe_count(
            "plugin.sync",
            1,
            applied=len(applied),
            skipped=len(skipped),
            failures=len(failures),
            result="ok" if not failures else "partial",
        )
        return _SyncOutcome(result=result, changes=tuple(changes))

    def _commit_sync_failure(
        self,
        name: str,
        *,
        entry: _AllowEntry,
        start_version: int,
        error: PluginError,
        had_active: bool,
        record_snapshot: Mapping[str, Any] | None = None,
    ) -> tuple[SyncFailure | None, tuple[str, Mapping[str, Any]] | None, bool]:
        with self.allowlist_lock(), self._lock:
            if self._state_version != start_version:
                self._observe_failure("sync", name, "SUPERSEDED", None)
                return (
                    SyncFailure(
                        plugin=name,
                        code="SUPERSEDED",
                        message="sync 提交时 state_version 已变化，新代际被丢弃",
                    ),
                    None,
                    False,
                )
            readable, current_entry = self._current_allowlist_entry(name)
            if not readable or current_entry != entry:
                # 提交失败结果前再次核对磁盘 allowlist：旧快照条目已消失/变化则放弃。
                change: tuple[str, Mapping[str, Any]] | None = None
                if readable and current_entry is None:
                    change = self._disable_removed_record_locked(name)
                elif record_snapshot is not None:
                    current_record = self._records.get(name)
                    if current_record is not None and current_record.state == "reloading":
                        _restore_record(current_record, record_snapshot)
                return None, change, True
            record = self._records.get(name)
            if record is None:
                record = _Record(name=name)
                self._records[name] = record
            record.state = "rolled_back"
            record.sha256 = entry.sha256
            record.path = entry.path
            record.format = entry.format
            record.last_error_code = error.code
            record.last_error_message = _safe_message(error)
            record.failed_entry = (entry.path, entry.sha256)
            record.updated_at = _utc_now()
            if not had_active:
                record.active_generation = None
                record.active_sha256 = None
            self._state_version += 1
            version = self._state_version
            failure = SyncFailure(plugin=name, code=error.code, message=_safe_message(error))
            change = (
                "sync_error",
                {
                    "plugin": name,
                    "code": error.code,
                    "message": _safe_message(error),
                    "state": record.state,
                    "state_version": version,
                },
            )
        self._observe_failure("sync", name, error.code, entry.sha256)
        return failure, change, False

    def watch(self, *, interval: float = 1.0, duration: float = 10.0) -> Iterator[WatchEvent]:
        """有界轮询 `sync_from_disk()`，迭代返回 `WatchEvent`（source="manager"）。"""
        _validate_watch_bounds(interval, duration)
        return self._watch_iter(float(interval), float(duration))

    def _watch_iter(self, interval: float, duration: float) -> Iterator[WatchEvent]:
        started = time.monotonic()
        deadline = started + duration
        seq = 0
        emitted = 0
        fatal_code: str | None = None
        fatal_message: str | None = None

        def _event(event: str, **fields: Any) -> WatchEvent:
            nonlocal seq
            seq += 1
            return WatchEvent(event=event, ts=_utc_now(), seq=seq, source="manager", **fields)

        while True:
            try:
                outcome = self._sync_from_disk()
            except PluginError as exc:
                code = exc.code
                fatal_code = code
                fatal_message = _safe_message(exc)
                emitted += 1
                yield _event(
                    "sync_error",
                    code=code,
                    message=fatal_message,
                    state=None,
                )
                safe_log("warning", "plugin.sync_fatal", code=code)
                break
            except Exception as exc:  # noqa: BLE001 - 观测/磁盘不可预期错误按 VALIDATION 终止
                fatal_code = "VALIDATION"
                fatal_message = _safe_message(exc)
                emitted += 1
                yield _event("sync_error", code=fatal_code, message=fatal_message, state=None)
                safe_log("warning", "plugin.sync_fatal", code=fatal_code)
                break

            for change_event, fields in outcome.changes:
                payload = dict(fields)
                emitted += 1
                if change_event in ("loaded", "enabled", "reloaded"):
                    yield _event(
                        change_event,
                        plugin=payload.get("plugin"),
                        state=payload.get("state"),
                        sha256=payload.get("sha256"),
                        state_version=payload.get("state_version"),
                    )
                elif change_event == "disabled":
                    yield _event(
                        "disabled",
                        plugin=payload.get("plugin"),
                        state=payload.get("state"),
                        state_version=payload.get("state_version"),
                    )
                else:
                    yield _event(
                        "sync_error",
                        plugin=payload.get("plugin"),
                        code=payload.get("code"),
                        message=payload.get("message"),
                        state=payload.get("state"),
                    )

            integrity_failures = [
                failure for failure in outcome.result.failures if failure.code == "INTEGRITY"
            ]
            if integrity_failures:
                # 校验漂移是致命磁盘错误：与 CLI disk_error(INTEGRITY) 同范围，终止 watch。
                fatal_code = "INTEGRITY"
                fatal_message = integrity_failures[0].message
                safe_log("warning", "plugin.sync_fatal", code=fatal_code)
                break

            now = time.monotonic()
            if now >= deadline:
                break
            time.sleep(min(interval, max(0.0, deadline - now)))
            if time.monotonic() >= deadline:
                # 最后一轮仍再同步一次，捕获睡眠期间落盘的变更。
                try:
                    outcome = self._sync_from_disk()
                except PluginError as exc:
                    fatal_code = exc.code
                    fatal_message = _safe_message(exc)
                    emitted += 1
                    yield _event(
                        "sync_error",
                        code=fatal_code,
                        message=fatal_message,
                        state=None,
                    )
                    safe_log("warning", "plugin.sync_fatal", code=fatal_code)
                except Exception as exc:  # noqa: BLE001
                    fatal_code = "VALIDATION"
                    fatal_message = _safe_message(exc)
                    emitted += 1
                    yield _event("sync_error", code=fatal_code, message=fatal_message, state=None)
                    safe_log("warning", "plugin.sync_fatal", code=fatal_code)
                else:
                    for change_event, fields in outcome.changes:
                        payload = dict(fields)
                        emitted += 1
                        if change_event in ("loaded", "enabled", "reloaded"):
                            yield _event(
                                change_event,
                                plugin=payload.get("plugin"),
                                state=payload.get("state"),
                                sha256=payload.get("sha256"),
                                state_version=payload.get("state_version"),
                            )
                        elif change_event == "disabled":
                            yield _event(
                                "disabled",
                                plugin=payload.get("plugin"),
                                state=payload.get("state"),
                                state_version=payload.get("state_version"),
                            )
                        else:
                            yield _event(
                                "sync_error",
                                plugin=payload.get("plugin"),
                                code=payload.get("code"),
                                message=payload.get("message"),
                                state=payload.get("state"),
                            )
                    integrity_failures = [
                        failure
                        for failure in outcome.result.failures
                        if failure.code == "INTEGRITY"
                    ]
                    if integrity_failures:
                        fatal_code = "INTEGRITY"
                        fatal_message = integrity_failures[0].message
                        safe_log("warning", "plugin.sync_fatal", code=fatal_code)
                break

        elapsed = round(time.monotonic() - started, 3)
        if fatal_code is not None:
            yield _event(
                "done",
                ok=False,
                reason=fatal_code,
                count=emitted,
                duration=elapsed,
            )
        else:
            yield _event(
                "done",
                ok=True,
                count=emitted,
                duration=elapsed,
            )

    # --- 构图快照 ------------------------------------------------------------

    def compose_registry(
        self, static: NodeRegistry | NodeRegistrySnapshot | None = None
    ) -> NodeRegistrySnapshot:
        """一次性取活动代际快照并与静态注册表组合成不可变 `NodeRegistrySnapshot`。

        同名类型冲突抛 `PluginValidationError`（不按先后覆盖）；已停用插件的
        节点类型在 `resolve` 时抛 `PluginDisabledError`。
        """
        static_snapshot: NodeRegistrySnapshot | None
        if static is None:
            static_snapshot = None
        elif isinstance(static, NodeRegistrySnapshot):
            static_snapshot = static
        else:
            static_snapshot = static.snapshot()

        with self._lock:
            active: dict[str, NodeFactory] = {}
            active_owner: dict[str, str] = {}
            disabled_types: dict[str, str] = {}
            for name in sorted(self._records):
                record = self._records[name]
                generation = record.active_generation
                if generation is not None and record.state in (
                    "enabled",
                    "reloading",
                    "rolled_back",
                ):
                    for node_type, factory in generation.factories.items():
                        owner = active_owner.get(node_type)
                        if owner is not None and owner != name:
                            raise PluginValidationError(
                                f"节点类型冲突：{node_type!r} 同时由插件 {owner!r} 与 {name!r} 提供",
                                details={"type": node_type, "plugins": [owner, name]},
                            )
                        active[node_type] = factory
                        active_owner[node_type] = name
                elif generation is None and record.node_names and record.state in (
                    "disabled",
                    "rolled_back",
                ):
                    for node_type in record.node_names:
                        disabled_types.setdefault(node_type, name)

        factories: dict[str, NodeFactory] = {}
        if static_snapshot is not None:
            static_types = static_snapshot.types()
            static_set = set(static_types)
            for node_type in active:
                if node_type in static_set:
                    raise PluginValidationError(
                        f"节点类型冲突：{node_type!r} 同时由静态注册表与插件提供",
                        details={"type": node_type, "source": "static"},
                    )
            for node_type in static_types:
                factories[node_type] = static_snapshot.resolve(node_type)

        for node_type, factory in active.items():
            factories[node_type] = factory

        blocked: dict[str, Callable[[], Exception]] = {}
        for node_type, plugin_name in disabled_types.items():
            if node_type in factories:
                continue
            blocked[node_type] = _disabled_factory(node_type, plugin_name)
        return NodeRegistrySnapshot(factories, blocked)

    # --- 观测 ---------------------------------------------------------------

    def _observe_success(self, op: str, name: str, sha256: str | None) -> None:
        safe_count(
            "plugin.lifecycle",
            1,
            event=op,
            result="ok",
            plugin=name,
            sha256=_short_hash(sha256),
        )

    def _observe_failure(
        self, op: str, name: str, code: str, sha256: str | None
    ) -> None:
        safe_count(
            "plugin.lifecycle",
            1,
            event=op,
            result="error",
            plugin=name,
            code=code,
            sha256=_short_hash(sha256),
        )
        safe_log(
            "warning",
            f"plugin.{op}.failed",
            plugin=name,
            code=code,
            sha256=_short_hash(sha256),
        )

    def _observe_sync_change(self, op: str, name: str) -> None:
        safe_count("plugin.lifecycle", 1, event=op, result="ok", plugin=name)


def _is_sha256(value: str) -> bool:
    return len(value) == 64 and all(ch in "0123456789abcdef" for ch in value)


def _validate_watch_bounds(interval: float, duration: float) -> None:
    for label, value, (low, high) in (
        ("interval", interval, WATCH_INTERVAL_RANGE),
        ("duration", duration, WATCH_DURATION_RANGE),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PluginError("USAGE", f"watch {label} 必须是数值：{value!r}")
        if not math.isfinite(float(value)) or not (low <= float(value) <= high):
            raise PluginError(
                "USAGE",
                f"watch {label} 超出范围 [{low}, {high}]：{value!r}",
            )


def _disabled_factory(node_type: str, plugin_name: str) -> Callable[[], Exception]:
    def _raise() -> Exception:
        return PluginDisabledError(
            f"插件 {plugin_name!r} 已停用，节点类型 {node_type!r} 不可用",
            details={"plugin": plugin_name, "type": node_type},
        )

    return _raise


__all__ = ["ALLOWLIST_FILE", "ALLOWLIST_VERSION", "PluginManager"]
