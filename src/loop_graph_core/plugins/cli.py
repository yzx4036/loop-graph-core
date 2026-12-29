"""插件系统 CLI（ADR 21 §7）：AI 调用友好的磁盘控制面。

入口：`python -m loop_graph_core.plugins <cmd>`（`__main__.py` 调 `main()`）。

契约摘要：

- 命令：`init` / `validate` / `inspect` / `list` / `enable` / `disable` /
  `reload` / `status` / `test` / `watch`；
- `--json` 为全局参数（子命令前后均可）：单次命令成功与错误都在 stdout 输出
  **恰好一个** JSON 对象且 stderr 为空；非 JSON 成功写 stdout、错误写 stderr
  且 stdout 为空。唯一例外是 `watch`：事件流始终是 stdout NDJSON（参数越界
  仍按单次命令规则输出错误）；
- 进程退出码始终只有 0/1（argparse 用法错误也返回 1，不是缺省的 2）；
- `--json` 错误对象固定形状：
  `{"ok": false, "command": "...", "plugin": "...", "error": {"code", "message", "details"}}`，
  `code` 取 ADR 21 §7.3 的 9 个稳定错误码，根因优先（由核心异常直接携带）；
- CLI 只写磁盘 allowlist，不替换任何运行中宿主的内存代际：宿主需调用
  `manager.sync_from_disk()` 或 `manager.watch()` 后生效；
- `list` / `inspect` / `status` / `watch` 只读静态信息，绝不执行插件代码。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
import time
import warnings
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, NoReturn, cast

from ..cli import utf8_stream
from ..clock import SystemClock
from ..graph import HAS_LANGGRAPH, DagSpec, NodeRegistry, build_graph, compile_graph
from ..redact import redact_secrets
from .declarative import DECLARATIVE_MANIFEST_FILES
from .errors import (
    ERROR_CODE_PRIORITY,
    PluginDisabledError,
    PluginError,
    PluginIntegrityError,
    PluginNotFoundError,
    PluginPathError,
    PluginReloadError,
    PluginValidationError,
    resolve_error_code,
)
from .manager import (
    WATCH_DURATION_RANGE,
    WATCH_INTERVAL_RANGE,
    PluginManager,
)
from .manifest import (
    ENTRY_FILE,
    MANIFEST_FILE,
    PluginInfo,
    PluginStatus,
    inspect_pinned,
    read_pinned_raw,
)

_EXIT_OK = 0
_EXIT_ERROR = 1

#: 框架缺省 app_dir 与插件发现子目录（与核心一致）。
_APP_DIR = ".loop-graph-core"
_PLUGIN_SUBDIR = "plugins"
_PLUGIN_PATHS_ENV = "LOOP_PLUGIN_PATHS"

#: CLI 只写磁盘 allowlist：提示宿主需要同步后生效。
_HOST_NOTE = "CLI 只修改磁盘 allowlist，不替换运行中宿主的内存代际；宿主需调用 sync_from_disk() 或 watch() 后生效"

#: 错误码根因优先级（高 → 低，ADR 21 §7.3）；单一真源在 `errors`，此处保留导出别名。
_STABLE_ERROR_CODES: frozenset[str] = frozenset(ERROR_CODE_PRIORITY)
#: CLI `watch` 的 `disk_error.code` 只允许这两个码（ADR 21 §7.4）。
_WATCH_DISK_CODES: frozenset[str] = frozenset({"VALIDATION", "INTEGRITY"})

#: 带 `<name>` 位置参数的子命令（用于用法错误对象里的 `plugin` 字段推断）。
_NAME_COMMANDS = frozenset({"init", "enable", "disable", "reload", "status", "test"})
#: 取值占用一个后续 token 的选项（用法错误上下文推断用）。
_VALUE_OPTIONS = frozenset({"--home", "--path", "--node", "--state", "--interval", "--duration"})

_MESSAGE_LIMIT = 400
_TEST_MAX_STEPS = 50
_CLOCK = SystemClock()

#: 测试 / 调用期间记录的 argv（argparse 用法错误时用于生成 `--json` 错误对象）。
_ACTIVE_ARGV: list[str] = []

_SKELETON_TEMPLATE = '''"""最小插件骨架（由 `python -m loop_graph_core.plugins init` 生成）。

v1 单文件自包含：插件目录不会加入 sys.path，请不要 import 目录内其他模块。
"""

from loop_graph_core.plugins import Plugin, plugin_node


@plugin_node(__NODE__)  # 节点类型名：DAG 里用 {"type": __NODE__} 引用
def build_node(node):  # 工厂收到 DAG 节点（node.params），返回接收 state 的节点函数
    def run(state):
        return {__NODE__: state.get("text", "")}  # 返回并入 state 的增量

    return run


PLUGIN = Plugin(name=__NAME__, version="0.1.0", api_version="1")
'''

_MANIFEST_TEMPLATE = """# 可选 manifest：字段缺省时按 plugin.py 的 PLUGIN 对象补齐。
# 禁止写 sha256（权威哈希只由 allowlist 记录）；entry 只允许 "plugin.py"。
name = __NAME__
version = "0.1.0"
api_version = "1"
entry = "plugin.py"
extension_points = ["node_factory"]
"""


# --- 通用工具 ----------------------------------------------------------------


def _utc_now() -> str:
    return _CLOCK.now().strftime("%Y-%m-%dT%H:%M:%SZ")


def _jsonable(value: Any) -> Any:
    """把 dataclass 字段 / tuple / Path / MappingProxyType 转成纯 JSON 结构。"""
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_jsonable(item) for item in value]
        if isinstance(value, (set, frozenset)):
            items.sort(key=repr)
        return items
    if isinstance(value, Path):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _dumps(payload: Any) -> str:
    return json.dumps(_jsonable(payload), ensure_ascii=False, indent=2) + "\n"


def _write_stdout(text: str, *, flush: bool = False) -> None:
    stream = utf8_stream(sys.stdout)
    stream.write(text)
    if flush:
        stream.flush()


def _write_stderr(text: str) -> None:
    print(text, file=utf8_stream(sys.stderr))


def _safe_message(message: str) -> str:
    return redact_secrets(str(message), limit=_MESSAGE_LIMIT)


def _closed_error(
    code: Any, details: Mapping[str, Any] | None = None
) -> tuple[str, dict[str, Any]]:
    """封闭错误码裁决（ADR 21 §7.3）：只输出 9 个稳定码，其余进 `details.additional`。

    - 候选码 = 主码 + `details.additional` 中的次级码；
    - 用 `resolve_error_code` 按根因优先级取主码；
    - 未知 / 非法 code 归一为 `VALIDATION`，原始值保留在 `details.additional`。
    """
    normalized: dict[str, Any] = dict(details or {})
    raw_code = "" if code is None else str(code)
    raw_additional = normalized.get("additional")
    if raw_additional is None:
        additional_items: list[Any] = []
    elif isinstance(raw_additional, (list, tuple)):
        additional_items = list(raw_additional)
    else:
        additional_items = [raw_additional]

    candidates: list[str] = []
    for item in [raw_code, *(None if value is None else str(value) for value in additional_items)]:
        if item and item not in candidates:
            candidates.append(item)
    known = [item for item in candidates if item in _STABLE_ERROR_CODES]
    resolved = resolve_error_code(known) if known else "VALIDATION"
    if not isinstance(resolved, str) or resolved not in _STABLE_ERROR_CODES:
        resolved = "VALIDATION"

    leftovers: list[str] = []
    for item in candidates:
        if item != resolved and item not in leftovers:
            leftovers.append(item)
    if leftovers:
        normalized["additional"] = leftovers
    else:
        normalized.pop("additional", None)
    return resolved, normalized


def _watcher_error_code(code: Any, details: Mapping[str, Any] | None = None) -> str:
    """`watch` 的 `disk_error.code` 映射：仅 `INTEGRITY` 或 `VALIDATION`。"""
    closed, _ = _closed_error(code, details)
    return closed if closed in _WATCH_DISK_CODES else "VALIDATION"


def _norm_path_key(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _resolve_home(ns: argparse.Namespace) -> Path:
    raw = getattr(ns, "home", None)
    if raw is None:
        return Path.home()
    return Path(str(raw)).expanduser()


@contextmanager
def _isolated_manager() -> Iterator[PluginManager]:
    """临时 home 下的隔离 manager（`inspect` / `validate` 只读，不需要真实 home）。"""
    with tempfile.TemporaryDirectory(prefix="lgc-plugin-cli-") as tmp:
        yield PluginManager(Path(tmp))


def _plugin_arg(ns: argparse.Namespace) -> str:
    value = getattr(ns, "name", "")
    return value if isinstance(value, str) else ""


# --- 序列化辅助 --------------------------------------------------------------


def _info_dict(info: PluginInfo) -> dict[str, Any]:
    return cast(dict[str, Any], _jsonable(asdict(info)))


def _status_dict(status: PluginStatus) -> dict[str, Any]:
    return cast(dict[str, Any], _jsonable(asdict(status)))


def _info_fingerprint(info: PluginInfo) -> tuple[Any, ...]:
    return (
        info.name,
        info.version,
        info.api_version,
        info.entry,
        info.extension_points,
        info.node_names,
        info.permissions,
        info.format,
    )


# --- 发现（只读静态，不执行插件代码） ----------------------------------------


def _discovery_roots(home: Path) -> list[Path]:
    roots: list[Path] = []
    raw_env = os.environ.get(_PLUGIN_PATHS_ENV, "")
    for item in raw_env.split(os.pathsep):
        text = item.strip()
        if text:
            roots.append(Path(text).expanduser())
    roots.append(home.expanduser() / _APP_DIR / _PLUGIN_SUBDIR)
    unique: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        key = _norm_path_key(root)
        if key in seen:
            continue
        seen.add(key)
        unique.append(root)
    return unique


def _iter_candidate_paths(home: Path) -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()
    for root in _discovery_roots(home):
        try:
            if not root.is_dir():
                continue
            children = sorted(root.iterdir(), key=lambda item: item.name)
        except OSError:
            continue
        for child in children:
            try:
                is_candidate = child.is_dir() or (
                    child.is_file()
                    and child.name in (ENTRY_FILE, *DECLARATIVE_MANIFEST_FILES)
                )
            except OSError:
                is_candidate = False
            if not is_candidate:
                continue
            key = _norm_path_key(child)
            if key in seen:
                continue
            seen.add(key)
            found.append(child)
    return found


def _discover_candidates(
    home: Path, manager: PluginManager | None = None
) -> dict[str, list[dict[str, Any]]]:
    """扫描发现根，静态解析候选插件（不执行代码），按名字分组。"""
    if manager is None:
        manager = PluginManager(home)
    named: dict[str, list[dict[str, Any]]] = {}
    for candidate in _iter_candidate_paths(home):
        record: dict[str, Any] = {"path": str(candidate), "ok": False, "metadata": None}
        fallback = candidate.name if candidate.is_dir() else candidate.parent.name
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                info = manager.inspect_path(candidate)
        except PluginError as exc:
            error_code, _ = _closed_error(exc.code, exc.details)
            record["error"] = {"code": error_code, "message": _safe_message(str(exc))}
            named.setdefault(fallback, []).append(record)
        else:
            record["ok"] = True
            record["metadata"] = _info_dict(info)
            named.setdefault(info.name or fallback, []).append(record)
    return named


# --- 单次命令实现（返回成功 payload；错误由 main 统一折算） ------------------


def _cmd_init(ns: argparse.Namespace) -> dict[str, Any]:
    name = str(ns.name)
    if not name or name != name.strip() or name in (".", ".."):
        raise PluginError("USAGE", f"插件名非法：{name!r}")
    if any(ch in '<>:"/\\|?*' or ord(ch) < 32 for ch in name):
        raise PluginError("USAGE", f"插件名含非法字符（不允许路径分隔符 / 盘符 / 控制字符）：{name!r}")

    raw_path = getattr(ns, "path", None)
    target = Path(str(raw_path)).expanduser() if raw_path is not None else Path.cwd() / name
    if target.is_symlink():
        raise PluginPathError(f"插件目标目录不得是符号链接：{target}")
    if target.exists() and not target.is_dir():
        raise PluginValidationError(f"插件目标路径已存在且不是目录：{target}")
    entry = target / ENTRY_FILE
    manifest_path = target / MANIFEST_FILE
    if entry.exists():
        raise PluginValidationError(f"目标目录已存在插件骨架：{entry}")
    want_manifest = bool(getattr(ns, "manifest", False))
    if want_manifest and manifest_path.exists():
        raise PluginValidationError(f"目标目录已存在 manifest：{manifest_path}")

    sanitized = re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_") or "node"
    source = _SKELETON_TEMPLATE.replace("__NAME__", repr(name)).replace("__NODE__", repr(sanitized))
    try:
        target.mkdir(parents=True, exist_ok=True)
        entry.write_text(source, encoding="utf-8", newline="\n")
        files = [ENTRY_FILE]
        if want_manifest:
            manifest_text = _MANIFEST_TEMPLATE.replace("__NAME__", json.dumps(name, ensure_ascii=False))
            manifest_path.write_text(manifest_text, encoding="utf-8", newline="\n")
            files.append(MANIFEST_FILE)
    except OSError as exc:
        raise PluginReloadError(f"写入插件骨架失败：{target}（{exc}）") from exc

    target_text = str(target)
    return {
        "ok": True,
        "command": "init",
        "plugin": name,
        "path": target_text,
        "files": files,
        "node_type": sanitized,
        "next": [
            f"python -m loop_graph_core.plugins inspect {target_text} --json",
            f"python -m loop_graph_core.plugins validate {target_text} --json",
            f"python -m loop_graph_core.plugins enable {name} --path {target_text} --json",
            f"python -m loop_graph_core.plugins test {name} --state '{{\"text\": \"hello\"}}' --json",
        ],
    }


def _cmd_validate(ns: argparse.Namespace) -> dict[str, Any]:
    with _isolated_manager() as manager:
        info = manager.validate_path(ns.path)
    return {
        "ok": True,
        "command": "validate",
        "plugin": info.name,
        "path": str(ns.path),
        "info": _info_dict(info),
    }


def _cmd_inspect(ns: argparse.Namespace) -> dict[str, Any]:
    with _isolated_manager() as manager:
        info = manager.inspect_path(ns.path)
    return {
        "ok": True,
        "command": "inspect",
        "plugin": info.name,
        "path": str(ns.path),
        "info": _info_dict(info),
        "permissions": list(info.permissions),
        "dependencies": [],
    }


def _cmd_list(ns: argparse.Namespace) -> dict[str, Any]:
    home = _resolve_home(ns)
    manager = PluginManager(home)
    # allowlist 与 pinned metadata 快照在跨进程 allowlist 锁内读取，避免与独立
    # CLI/宿主写入交错；本命令只读静态信息，不执行插件代码。
    with manager.allowlist_lock():
        allow = manager._read_allowlist()
        discovered = _discover_candidates(home, manager)
        names = sorted(set(allow) | set(discovered))
        items: list[dict[str, Any]] = []
        for name in names:
            allowlisted = name in allow
            candidates = discovered.get(name, [])
            enabled = False
            state_value: str | None = None
            pinned: str | None = None
            if allowlisted:
                status = manager.status(name)
                enabled = status.enabled
                state_value = status.state
                pinned = status.sha256
            # allowlist 条目的 metadata 只来自该条目自身的 pinned bytes；读取或静态
            # 解析失败不得回退到发现候选 metadata。纯发现候选才用候选自身 metadata。
            metadata: dict[str, Any] | None = None
            actual_sha: str | None = None
            drift: bool | None = None
            item_error: dict[str, Any] | None = None
            path_value: str | None = str(allow[name].path) if allowlisted else None
            if allowlisted:
                entry = allow[name]
                try:
                    pinned_raw = read_pinned_raw(entry.path)
                except PluginError as exc:
                    error_code, _ = _closed_error(exc.code, exc.details)
                    drift = True
                    item_error = {"code": error_code, "message": _safe_message(str(exc))}
                else:
                    actual_sha = pinned_raw.sha256
                    drift = actual_sha != entry.sha256
                    try:
                        with warnings.catch_warnings():
                            warnings.simplefilter("ignore")
                            metadata = _info_dict(inspect_pinned(pinned_raw))
                    except PluginError as exc:
                        error_code, _ = _closed_error(exc.code, exc.details)
                        drift = True
                        metadata = None
                        item_error = {"code": error_code, "message": _safe_message(str(exc))}
            elif candidates:
                path_value = candidates[0]["path"]
                metadata = next(
                    (item["metadata"] for item in candidates if item["ok"]), None
                )
            item: dict[str, Any] = {
                "name": name,
                "path": path_value,
                "in_allowlist": allowlisted,
                "enabled": enabled,
                "state": state_value,
                "sha256": pinned,
                "actual_sha256": actual_sha,
                "drift": drift,
                "metadata": metadata,
                "candidates": candidates,
            }
            if item_error is not None:
                item["error"] = item_error
            items.append(item)
    return {
        "ok": True,
        "command": "list",
        "plugin": "",
        "home": str(home),
        "discovery_roots": [str(root) for root in _discovery_roots(home)],
        "plugins": items,
    }


def _cmd_enable(ns: argparse.Namespace) -> dict[str, Any]:
    manager = PluginManager(_resolve_home(ns))
    status = manager.enable(str(ns.name), ns.path, refresh=bool(getattr(ns, "refresh", False)))
    return {
        "ok": True,
        "command": "enable",
        "plugin": status.name,
        "status": _status_dict(status),
        "host_note": _HOST_NOTE,
    }


def _cmd_disable(ns: argparse.Namespace) -> dict[str, Any]:
    manager = PluginManager(_resolve_home(ns))
    status = manager.disable(str(ns.name))
    return {
        "ok": True,
        "command": "disable",
        "plugin": status.name,
        "status": _status_dict(status),
        "host_note": _HOST_NOTE,
    }


def _cmd_reload(ns: argparse.Namespace) -> dict[str, Any]:
    name = str(ns.name)
    home = _resolve_home(ns)
    manager = PluginManager(home)
    with manager.allowlist_lock():
        allow = manager._read_allowlist()
    raw_path = getattr(ns, "path", None)
    if name not in allow:
        # 未在 allowlist 显式启用：区分「插件存在但未启用」（DISABLED）与「不存在」（NOT_FOUND）。
        if raw_path is not None:
            if Path(str(raw_path)).expanduser().exists():
                raise PluginDisabledError(f"插件 {name!r} 未在 allowlist 显式启用，请先 enable")
            raise PluginNotFoundError(f"插件路径不存在：{raw_path}")
        if name in _discover_candidates(home, manager):
            raise PluginDisabledError(f"插件 {name!r} 未在 allowlist 显式启用，请先 enable")
        raise PluginNotFoundError(f"插件不存在：{name!r}")

    if bool(getattr(ns, "refresh", False)):
        # `manager.reload` 没有 refresh 参数：显式重新固化走同样的 pinned 校验 +
        # allowlist 重写路径（`enable(..., refresh=True)`），供宿主同步识别新哈希。
        target = str(raw_path) if raw_path is not None else str(allow[name].path)
        status = manager.enable(name, target, refresh=True)
    else:
        # 先载入当前 allowlist 代际，使 reload 走 pinned 哈希校验与代际切换。
        manager.sync_from_disk()
        status = manager.reload(name, path=raw_path)
    return {
        "ok": True,
        "command": "reload",
        "plugin": status.name,
        "status": _status_dict(status),
        "host_note": _HOST_NOTE,
    }


def _cmd_status(ns: argparse.Namespace) -> dict[str, Any]:
    name = str(ns.name)
    manager = PluginManager(_resolve_home(ns))
    # allowlist 与同一份 pinned bytes 的哈希/静态 metadata 在跨进程 allowlist 锁内
    # 读取，避免与独立 CLI/宿主写入交错；本命令不执行插件代码。
    with manager.allowlist_lock():
        status = manager.status(name)
        try:
            allow = manager._read_allowlist()
        except PluginError:
            allow = {}
        entry = allow.get(name)
        pinned_sha = entry.sha256 if entry is not None else status.sha256
        path_value = entry.path if entry is not None else status.path
        actual_sha: str | None = None
        drift = False
        info_payload: dict[str, Any] | None = None
        error_payload: dict[str, Any] | None = None
        if path_value:
            try:
                pinned_raw = read_pinned_raw(path_value)
            except PluginError as exc:
                drift = True
                code, details = _closed_error(exc.code, exc.details)
                error_payload = {
                    "code": code,
                    "message": _safe_message(str(exc)),
                    "details": _jsonable(details),
                }
            else:
                # 同一份 pinned bytes 同时给出 actual_sha256 与静态 metadata，
                # 不在哈希读取后再重读路径拼接新元数据。
                actual_sha = pinned_raw.sha256
                drift = pinned_sha is not None and actual_sha != pinned_sha
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore")
                        info = inspect_pinned(pinned_raw)
                except PluginError as exc:
                    code, details = _closed_error(exc.code, exc.details)
                    error_payload = {
                        "code": code,
                        "message": _safe_message(str(exc)),
                        "details": _jsonable(details),
                    }
                else:
                    info_payload = _info_dict(info)
    payload: dict[str, Any] = {
        "ok": True,
        "command": "status",
        "plugin": status.name,
        "status": _status_dict(status),
        "allowlist": (
            {"path": path_value, "sha256": pinned_sha} if entry is not None else None
        ),
        "sha256": pinned_sha,
        "actual_sha256": actual_sha,
        "drift": drift,
        "info": info_payload,
        "permissions": list(info_payload["permissions"]) if info_payload else [],
    }
    if error_payload is not None:
        payload["error"] = error_payload
    return payload


def _parse_state_arg(raw: str | None) -> dict[str, Any]:
    if raw is None:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise PluginError("USAGE", f"--state 必须是合法 JSON 对象：{exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise PluginError("USAGE", f"--state 必须是 JSON 对象，实际 {type(parsed).__name__}")
    return cast(dict[str, Any], parsed)


def _cmd_test(ns: argparse.Namespace) -> dict[str, Any]:
    name = str(ns.name)
    home = _resolve_home(ns)
    state_obj = _parse_state_arg(getattr(ns, "state", None))
    raw_path = getattr(ns, "path", None)

    with tempfile.TemporaryDirectory(prefix="lgc-plugin-test-") as tmp:
        manager = PluginManager(Path(tmp))
        if raw_path is not None:
            # 显式 --path：在隔离 home 里直接 enable，不读真实 allowlist。
            status = manager.enable(name, str(raw_path))
        else:
            # 先从 allowlist 固定 path 读取一次 pinned bytes 并比对权威哈希；
            # 不匹配立即 INTEGRITY，绝不执行漂移后的插件代码。
            source = PluginManager(home)
            allow = source._read_allowlist()
            entry = allow.get(name)
            if entry is None:
                raise PluginNotFoundError(f"插件不存在：{name!r}")
            raw = read_pinned_raw(entry.path)
            if raw.sha256 != entry.sha256:
                raise PluginIntegrityError(
                    f"插件 {name!r} 内容哈希与 allowlist 不一致（需显式 enable --refresh）",
                    details={
                        "expected_sha256": entry.sha256,
                        "actual_sha256": raw.sha256,
                    },
                )
            # 把已校验的同一份 pinned bytes 落入隔离 home 再 enable/test，
            # 保证执行内容与刚校验的字节逐字节一致（不在校验后重读原路径）。
            staged = Path(tmp) / "pinned-plugin"
            staged.mkdir(parents=True, exist_ok=True)
            files = raw.files if raw.files else None
            if files:
                for rel_path, content in files.items():
                    destination = staged / rel_path
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(content)
            else:
                (staged / ENTRY_FILE).write_bytes(raw.entry_bytes)
                if raw.manifest_bytes is not None:
                    (staged / MANIFEST_FILE).write_bytes(raw.manifest_bytes)
            status = manager.enable(name, staged)

        snapshot = manager.compose_registry()
        available = snapshot.types()
        node_type = getattr(ns, "node", None)
        if node_type is None:
            node_type = available[0] if available else ""
        node_type = str(node_type)
        if not available:
            raise PluginValidationError(f"插件 {name!r} 没有注册任何节点类型，无法测试")
        if node_type not in available:
            raise PluginValidationError(
                f"插件 {name!r} 未声明节点类型 {node_type!r}",
                details={"available": list(available)},
            )

        dag = DagSpec.from_dict(
            {
                "schema_version": 1,
                "entry": "n1",
                "nodes": [{"id": "n1", "type": node_type}],
            }
        )
        # 运行时契约：build_graph 接受 NodeRegistrySnapshot（ADR 21 §6.3 原子代际快照）。
        registry = cast(NodeRegistry, snapshot)
        engines_order: tuple[str, ...] = ("minigraph", "langgraph") if HAS_LANGGRAPH else ("minigraph",)
        engines: dict[str, Any] = {}
        try:
            spec = build_graph(dag, registry)
            for engine in engines_order:
                started = time.perf_counter()
                compiled = compile_graph(spec, max_steps=_TEST_MAX_STEPS, engine=engine)
                output = compiled.invoke(state_obj)
                elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
                engines[engine] = {
                    "ok": True,
                    "output": _jsonable(output),
                    "elapsed_ms": elapsed_ms,
                }
        except PluginError:
            raise
        except Exception as exc:  # 插件测试执行失败统一归为 RELOAD_FAILED
            raise PluginReloadError(
                f"插件测试执行失败：{type(exc).__name__}: {_safe_message(str(exc))}",
                details={"stage": "test", "exception": type(exc).__name__},
            ) from exc

    return {
        "ok": True,
        "command": "test",
        "plugin": name,
        "node_type": node_type,
        "state": state_obj,
        "sha256": status.sha256,
        "engines": engines,
    }


# --- watch：磁盘观察（绝不执行插件代码） --------------------------------------


def _validate_watch_args(interval: float, duration: float) -> tuple[float, float]:
    for label, value, (low, high) in (
        ("interval", interval, WATCH_INTERVAL_RANGE),
        ("duration", duration, WATCH_DURATION_RANGE),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PluginError("USAGE", f"watch {label} 必须是数值：{value!r}")
        if not math.isfinite(float(value)) or not (low <= float(value) <= high):
            raise PluginError("USAGE", f"watch {label} 超出范围 [{low}, {high}]：{value!r}")
    return float(interval), float(duration)


def _disk_fingerprint(home: Path) -> dict[str, tuple[Any, ...]]:
    """磁盘 allowlist + 静态元数据指纹；只读、不执行插件代码。

    - allowlist 不可读 / 不可解析 → `VALIDATION`（由 `_read_allowlist` 抛出）；
    - allowlist 条目的 pinned 内容无法校验或哈希漂移 → `INTEGRITY`。
    """
    manager = PluginManager(home)
    # allowlist + pinned 指纹快照在跨进程 allowlist 锁内读取，避免与独立
    # CLI/宿主的写入交错；只读、不执行插件代码。
    with manager.allowlist_lock():
        allow = manager._read_allowlist()
        allow_keys = {_norm_path_key(entry.path) for entry in allow.values()}
        fingerprints: dict[str, tuple[Any, ...]] = {}

        for name in sorted(allow):
            entry = allow[name]
            try:
                raw = read_pinned_raw(entry.path)
            except PluginError as exc:
                raise PluginIntegrityError(
                    f"插件 {name!r} 无法校验 pinned 内容（漂移）：{exc}",
                    details={"plugin": name, "cause": exc.code},
                ) from exc
            if raw.sha256 != entry.sha256:
                raise PluginIntegrityError(
                    f"插件 {name!r} 内容哈希与 allowlist 不一致（漂移）",
                    details={
                        "plugin": name,
                        "expected_sha256": entry.sha256,
                        "actual_sha256": raw.sha256,
                    },
                )
            # 哈希已匹配：静态解析同一份 pinned bytes（不重读路径）。
            # 静态/manifest 解析失败不是内容漂移：保留原始错误（VALIDATION / API_VERSION），
            # 由 `_poll_disk` 按 watch 契约映射，绝不包装成 INTEGRITY。
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                info = inspect_pinned(raw)
            fingerprints[name] = (
                "allowlist",
                str(entry.path),
                entry.sha256,
                _info_fingerprint(info),
            )

        discovered = _discover_candidates(home, manager)
        grouped: dict[str, list[tuple[Any, ...]]] = {}
        for disc_name, records in discovered.items():
            for record in records:
                if _norm_path_key(record["path"]) in allow_keys:
                    continue
                if record["ok"]:
                    meta_json = json.dumps(record["metadata"], sort_keys=True, ensure_ascii=False)
                    fingerprint: tuple[Any, ...] = ("discovery", record["path"], meta_json)
                else:
                    error_code = (record.get("error") or {}).get("code")
                    fingerprint = ("discovery_error", record["path"], error_code)
                grouped.setdefault(disc_name, []).append(fingerprint)
        for disc_name, entries in grouped.items():
            key = disc_name if disc_name not in fingerprints else f"{disc_name}#discovery"
            fingerprints[key] = tuple(sorted(entries, key=repr))
        return fingerprints


def _diff_fingerprints(
    previous: Mapping[str, Any], current: Mapping[str, Any]
) -> list[str]:
    names = sorted(set(previous) | set(current))
    return [name for name in names if previous.get(name) != current.get(name)]


def _poll_disk(
    home: Path,
) -> tuple[dict[str, tuple[Any, ...]] | None, str | None, str | None]:
    """轮询一次磁盘；返回 `(fingerprint, fatal_code, fatal_message)`。"""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return _disk_fingerprint(home), None, None
    except PluginError as exc:
        return None, _watcher_error_code(exc.code, exc.details), _safe_message(str(exc))
    except Exception as exc:  # noqa: BLE001 - 磁盘不可预期错误按 VALIDATION 终止
        return None, "VALIDATION", f"{type(exc).__name__}: {_safe_message(str(exc))}"


def _emit_ndjson(record: Mapping[str, Any]) -> None:
    line = json.dumps(_jsonable(record), ensure_ascii=False, separators=(",", ":"))
    _write_stdout(line + "\n", flush=True)


def _cmd_watch(ns: argparse.Namespace) -> int:
    # 参数越界在进入事件流之前按单次命令规则抛 USAGE（由 main 折算）。
    interval, duration = _validate_watch_args(
        float(getattr(ns, "interval", 1.0)), float(getattr(ns, "duration", 10.0))
    )
    home = _resolve_home(ns)
    started = time.monotonic()
    deadline = started + duration
    seq = 0
    emitted = 0
    previous: dict[str, tuple[Any, ...]] | None = None
    fatal_code: str | None = None
    fatal_message: str | None = None

    def emit(event: str, **fields: Any) -> None:
        nonlocal seq, emitted
        seq += 1
        emitted += 1
        record: dict[str, Any] = {
            "event": event,
            "ts": _utc_now(),
            "seq": seq,
            "source": "cli",
        }
        for key, value in fields.items():
            if value is not None:
                record[key] = value
        _emit_ndjson(record)

    def poll() -> bool:
        nonlocal previous, fatal_code, fatal_message
        snapshot, code, message = _poll_disk(home)
        if code is not None:
            fatal_code = code
            fatal_message = message or ""
            emit("disk_error", code=code, message=fatal_message)
            return True
        assert snapshot is not None
        if previous is None:
            emit("unchanged")
        else:
            changed = _diff_fingerprints(previous, snapshot)
            if changed:
                emit("disk_changed", changed=changed)
            else:
                emit("unchanged")
        previous = snapshot
        return False

    while True:
        if poll():
            break
        now = time.monotonic()
        if now >= deadline:
            break
        time.sleep(min(interval, max(0.0, deadline - now)))
        if time.monotonic() >= deadline:
            # 最后一轮仍再轮询一次，捕获睡眠期间落盘的变更。
            poll()
            break

    elapsed = round(time.monotonic() - started, 3)
    seq += 1
    done: dict[str, Any] = {
        "event": "done",
        "ts": _utc_now(),
        "seq": seq,
        "source": "cli",
        "ok": fatal_code is None,
        "count": emitted,
        "duration": elapsed,
    }
    if fatal_code is not None:
        done["reason"] = fatal_code
    _emit_ndjson(done)
    return _EXIT_ERROR if fatal_code is not None else _EXIT_OK


# --- 输出渲染 ----------------------------------------------------------------


def _emit_success(payload: Mapping[str, Any], *, json_mode: bool) -> int:
    if json_mode:
        _write_stdout(_dumps(payload))
    else:
        _write_stdout(_render_text(payload))
    return _EXIT_OK


def _emit_error(
    command: str,
    plugin: str,
    code: str,
    message: str,
    details: Mapping[str, Any],
    *,
    json_mode: bool,
) -> int:
    closed_code, closed_details = _closed_error(code, details)
    code = closed_code
    details = closed_details
    text = _safe_message(message) if message else ""
    safe_details = cast(dict[str, Any], _jsonable(dict(details)))
    if json_mode:
        _write_stdout(
            _dumps(
                {
                    "ok": False,
                    "command": command,
                    "plugin": plugin,
                    "error": {"code": code, "message": text, "details": safe_details},
                }
            )
        )
    else:
        prefix = f"{command}: " if command else ""
        suffix = f" [{plugin}]" if plugin else ""
        _write_stderr(f"{prefix}{code}{suffix}: {text}")
    return _EXIT_ERROR


def _scalar_text(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _render_field(key: str, value: Any, indent: int) -> list[str]:
    pad = "  " * indent
    if isinstance(value, Mapping):
        lines = [f"{pad}{key}:"]
        for child_key, child_value in value.items():
            lines.extend(_render_field(str(child_key), child_value, indent + 1))
        return lines
    if isinstance(value, (list, tuple)):
        if not value:
            return [f"{pad}{key}: []"]
        lines = [f"{pad}{key}:"]
        for item in value:
            if isinstance(item, (Mapping, list, tuple)):
                lines.append(f"{pad}  - {json.dumps(_jsonable(item), ensure_ascii=False)}")
            else:
                lines.append(f"{pad}  - {_scalar_text(item)}")
        return lines
    return [f"{pad}{key}: {_scalar_text(value)}"]


def _render_text(payload: Mapping[str, Any]) -> str:
    command = str(payload.get("command", ""))
    status_word = "ok" if payload.get("ok") else "error"
    lines = [f"{command}: {status_word}"]
    for key, value in payload.items():
        if key in ("ok", "command"):
            continue
        lines.extend(_render_field(str(key), value, 0))
    return "\n".join(lines) + "\n"


# --- argparse 与入口 ---------------------------------------------------------


def _guess_context(argv: Sequence[str]) -> tuple[str, str]:
    """从 argv 猜测 `(command, plugin)`，用于 argparse 用法错误对象。"""
    command = ""
    plugin = ""
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--json":
            index += 1
            continue
        if token in _VALUE_OPTIONS:
            index += 2
            continue
        if token.startswith("-"):
            index += 1
            continue
        command = token
        rest = index + 1
        while rest < len(argv):
            candidate = argv[rest]
            if candidate == "--json":
                rest += 1
                continue
            if candidate in _VALUE_OPTIONS:
                rest += 2
                continue
            if candidate.startswith("-"):
                rest += 1
                continue
            plugin = candidate
            break
        break
    if command not in _NAME_COMMANDS:
        plugin = ""
    return command, plugin


class _Parser(argparse.ArgumentParser):
    """用法错误统一退出码 1；argv 含 `--json` 时输出固定形状 JSON 错误对象。"""

    def error(self, message: str) -> NoReturn:
        argv = list(_ACTIVE_ARGV)
        command, plugin = _guess_context(argv)
        if "--json" in argv:
            _emit_error(
                command,
                plugin,
                "USAGE",
                message,
                {"argv": argv},
                json_mode=True,
            )
        else:
            self.print_usage(utf8_stream(sys.stderr))
            _write_stderr(f"{self.prog}: error: {message}")
        raise SystemExit(_EXIT_ERROR)


def _add_global_flags(parser: argparse.ArgumentParser, *, subcommand: bool) -> None:
    json_default: Any = argparse.SUPPRESS if subcommand else False
    home_default: Any = argparse.SUPPRESS if subcommand else None
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json",
        default=json_default,
        help="机器可读输出：单次命令在 stdout 输出恰好一个 JSON 对象",
    )
    parser.add_argument(
        "--home",
        dest="home",
        default=home_default,
        metavar="<home>",
        help="宿主 home 目录（缺省为当前用户 home；allowlist 位于 <home>/.loop-graph-core/plugins.json）",
    )


_HANDLERS: dict[str, Any] = {
    "init": _cmd_init,
    "validate": _cmd_validate,
    "inspect": _cmd_inspect,
    "list": _cmd_list,
    "enable": _cmd_enable,
    "disable": _cmd_disable,
    "reload": _cmd_reload,
    "status": _cmd_status,
    "test": _cmd_test,
}


def build_parser() -> argparse.ArgumentParser:
    """构造插件 CLI 的 argparse 命令树。"""
    parser = _Parser(
        prog="python -m loop_graph_core.plugins",
        description="loop-graph-core 插件系统 CLI（磁盘 allowlist 控制面，ADR 21 §7）",
    )
    _add_global_flags(parser, subcommand=False)
    sub = parser.add_subparsers(dest="command", required=True, metavar="<cmd>")

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        child = sub.add_parser(name, help=help_text)
        _add_global_flags(child, subcommand=True)
        return child

    p_init = add("init", "生成最小插件骨架 plugin.py（可选 plugin.toml）；不执行插件代码")
    p_init.add_argument("name", help="插件名（同时作为缺省目录名）")
    p_init.add_argument("--path", default=None, metavar="<dir>", help="目标插件目录（缺省 <当前目录>/<name>）")
    p_init.add_argument("--manifest", action="store_true", help="同时生成可选 plugin.toml")

    p_validate = add("validate", "静态检查后从 pinned bytes 动态执行校验；不写 allowlist")
    p_validate.add_argument("path", help="插件目录或入口文件（plugin.py / plugin.yaml / plugin.json）路径")

    p_inspect = add("inspect", "静态解析插件元数据（不执行代码，dynamic_validated=false）")
    p_inspect.add_argument("path", help="插件目录或入口文件（plugin.py / plugin.yaml / plugin.json）路径")

    add("list", "列出发现候选与 allowlist 状态（不执行代码）")

    p_enable = add("enable", "显式授权启用：校验并写 allowlist（宿主 sync_from_disk() 后生效）")
    p_enable.add_argument("name", help="插件名（须与 PLUGIN.name 一致）")
    p_enable.add_argument("--path", required=True, metavar="<path>", help="插件目录或 plugin.py 路径")
    p_enable.add_argument("--refresh", action="store_true", help="哈希漂移后显式重新固化 allowlist 哈希")

    p_disable = add("disable", "停用插件：移除 allowlist 条目（宿主 sync_from_disk() 后生效）")
    p_disable.add_argument("name", help="插件名")

    p_reload = add("reload", "对 allowlist 条目重新做 pinned 校验并更新 allowlist；不切换运行中宿主")
    p_reload.add_argument("name", help="插件名")
    p_reload.add_argument("--path", default=None, metavar="<path>", help="可选：覆盖插件路径")
    p_reload.add_argument("--refresh", action="store_true", help="显式重新固化 allowlist 哈希")

    p_status = add("status", "只读磁盘/allowlist 状态（不执行代码）")
    p_status.add_argument("name", help="插件名")

    p_test = add("test", "在临时隔离 home 下走 enable→compose→build→compile→invoke 全链")
    p_test.add_argument("name", help="插件名")
    p_test.add_argument("--node", default=None, metavar="<type>", help="要执行的节点类型（缺省取第一个）")
    p_test.add_argument("--state", default=None, metavar="<json>", help="节点输入 state（JSON 对象，缺省 {}）")
    p_test.add_argument("--path", default=None, metavar="<path>", help="可选：不读 allowlist，直接从该路径 enable")

    p_watch = add("watch", "磁盘观察：轮询 allowlist/静态元数据变化，输出 NDJSON 事件（不执行插件代码）")
    p_watch.add_argument("--interval", type=float, default=1.0, metavar="<s>", help="轮询间隔秒（0.1..60，缺省 1.0）")
    p_watch.add_argument("--duration", type=float, default=10.0, metavar="<s>", help="总时长秒（0.1..3600，缺省 10.0）")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口：始终返回 0/1（成功 0，任何错误含用法错误 1）。"""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    _ACTIVE_ARGV[:] = raw_argv
    parser = build_parser()
    try:
        ns = parser.parse_args(raw_argv)
    except SystemExit as exc:
        code = exc.code
        if code in (0, None):
            return _EXIT_OK
        return _EXIT_ERROR

    command = str(ns.command)
    json_mode = bool(getattr(ns, "json", False))

    if command == "watch":
        try:
            return _cmd_watch(ns)
        except PluginError as exc:
            return _emit_error(
                command, "", exc.code, str(exc), exc.details, json_mode=json_mode
            )
        except Exception as exc:  # noqa: BLE001 - 防御：未分类错误也折算为 0/1 退出码与 JSON 错误对象
            return _emit_error(
                command,
                "",
                "RELOAD_FAILED",
                f"未分类执行错误：{type(exc).__name__}: {exc}",
                {"exception": type(exc).__name__},
                json_mode=json_mode,
            )

    handler = _HANDLERS[command]
    plugin_name = _plugin_arg(ns)
    try:
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            payload = handler(ns)
        messages = [str(item.message) for item in caught]
        if messages:
            payload["warnings"] = messages
    except PluginError as exc:
        return _emit_error(
            command, plugin_name, exc.code, str(exc), exc.details, json_mode=json_mode
        )
    except Exception as exc:  # noqa: BLE001 - 防御：未分类错误归为 RELOAD_FAILED
        return _emit_error(
            command,
            plugin_name,
            "RELOAD_FAILED",
            f"未分类执行错误：{type(exc).__name__}: {exc}",
            {"exception": type(exc).__name__},
            json_mode=json_mode,
        )
    return _emit_success(payload, json_mode=json_mode)


__all__ = ["ERROR_CODE_PRIORITY", "build_parser", "main"]
