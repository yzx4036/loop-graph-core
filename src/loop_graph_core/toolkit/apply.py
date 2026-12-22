"""补丁安全落地与回滚：预检 → 备份清单 → 全量校验 → 原子恢复。

安全口径（沿用 bugfix-loop `runner.apply`）：

- 只接受 modify / create；delete / rename / copy / mode 变更 / binary /
  symlink / submodule 一律拒绝；
- 路径先过 `patch -p1` 语义与 `safe_repo_path`，目标或父级是符号链接即拒绝；
- 解析器不自证：真实命令在一份一次性副本里试跑，前后快照差必须等于解析出的目标集；
- 写入前备份既有目标并校验 sha256 / mode；任一失败整体回滚；
- 回滚是全量前置校验（一个坏备份 → 一个字节都不写），恢复经唯一临时文件原子替换。

提取自 bugfix-loop `runner.py` 的 apply/revert 段，去掉线程 state 依赖：
调用方负责持锁（线程锁 + 仓库锁）并把 `backup_root` 放在自己的线程目录下。

前提：非 git 工作树需要系统 `patch`（`patch_unavailable_reason` 给出安装提示）。
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..errors import ExecutionFailure
from ..store import save_json_atomic
from .patch import (
    check_rel_path,
    parse_patch,
    patch_real_path,
    patch_unavailable_reason,
)
from .process import run_cmd
from .repo import repo_sandbox, safe_repo_path

#: Git 文件模式 → 本地 chmod 位（只允许普通文件两种）。
MODE_TO_CHMOD = {"100644": 0o644, "100755": 0o755}
#: 拒绝落地的补丁类别（只接受 modify / create）。
UNSUPPORTED_KINDS = ("delete", "rename", "copy", "mode", "binary")
#: 备份目录里的清单文件名。
MANIFEST_FILE = "manifest.json"
#: 进程内落地序号：与 pid 组合成唯一 apply_id（不用 uuid4，保持源码确定性）。
_APPLY_SEQUENCE = itertools.count(1)


def _new_apply_id() -> str:
    """时间戳 + pid + 进程内序号：同一进程内绝不重复，跨进程由 pid 区分。"""
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    return f"{stamp}-{os.getpid()}-{next(_APPLY_SEQUENCE)}"


class PatchApplyError(RuntimeError, ExecutionFailure):
    """补丁落地 / 回滚失败（校验不通过、备份损坏、后端写入失败等）。"""


@dataclass(frozen=True)
class PatchResult:
    """一次 apply / revert 的结果（dry_run 时不写仓库）。"""

    applied: bool
    dry_run: bool
    files: tuple[str, ...]
    output: str
    backup_dir: Path | None = None
    manifest: Mapping[str, Any] | None = None


# --------------------------------------------------------------------------- #
# 基础检查
# --------------------------------------------------------------------------- #


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _mode_matches(path: Path, mode: int) -> bool:
    """path 是否具备 mode（Windows 上只看只读位：msvcrt 平台没有完整权限位）。"""
    actual = _file_mode(path)
    if os.name == "nt":  # pragma: no cover - 本机 POSIX，Windows 分支只保证可移植性
        return bool(actual & stat.S_IWRITE) == bool(mode & stat.S_IWRITE)
    return actual == mode


def _assert_no_symlink(repo: Path, rel: str) -> None:
    """拒绝目标或其父级（仓库内）是符号链接：patch 会把链接替换成普通文件。"""
    current = Path(repo)
    for part in rel.split("/"):
        current = current / part
        if current.is_symlink():
            raise PatchApplyError(f"refusing to write through symlink: {rel} ({current} is a symlink)")


def _entry_category(entry: Any) -> str | None:
    """单个补丁条目的不支持类别名；支持则 None。"""
    if entry.kind in UNSUPPORTED_KINDS:
        return entry.kind
    if entry.mode == "120000":
        return "symlink"
    if entry.mode == "160000":
        return "submodule"
    if entry.mode not in (None, "100644", "100755"):
        return f"mode {entry.mode}"
    return None


def _validate_patch_for_apply(patch: str, declared: Sequence[str] | None) -> dict[str, tuple[str, str | None]]:
    """在写任何字节之前完整解析并校验补丁体。

    返回 ``{相对路径: (kind, git mode)}``；不支持的类别 / 畸形条目 / 声明与补丁体
    不一致都抛 `PatchApplyError`（列出两边的路径集合）。
    """
    entries = parse_patch(patch)
    if not entries:
        raise PatchApplyError("thread has no parseable patch")
    parsed: dict[str, tuple[str, str | None]] = {}
    for entry in entries:
        label = entry.new_path or entry.old_path or "?"
        category = _entry_category(entry)
        if category:
            raise PatchApplyError(f"unsupported patch category {category!r}: {label}")
        if entry.kind == "create":
            if entry.old_path is not None:
                raise PatchApplyError(f"malformed create entry (old end is not /dev/null): {label}")
            rel = patch_real_path(entry.new_path or "")
        elif entry.kind == "modify":
            if entry.old_path is None or entry.new_path is None:
                raise PatchApplyError(f"malformed modify entry (missing old/new end): {label}")
            old_rel = patch_real_path(entry.old_path)
            new_rel = patch_real_path(entry.new_path)
            if old_rel != new_rel:
                raise PatchApplyError(f"unsupported patch category 'rename': {old_rel} -> {new_rel}")
            rel = new_rel
        else:
            raise PatchApplyError(f"unsupported patch category {entry.kind!r}: {label}")
        parsed[check_rel_path(rel)] = (entry.kind, entry.mode)

    declared_set = {check_rel_path(rel) for rel in declared or []}
    if set(parsed) != declared_set:
        raise PatchApplyError(
            "patch_files declaration does not match the patch body: "
            f"declared={sorted(declared_set)} parsed={sorted(parsed)}"
        )
    return parsed


def _run_patch_cmd(cmd: str, repo: Path, patch: str) -> tuple[int, str]:
    code, output = run_cmd(cmd, cwd=str(repo), input_text=patch)
    return code, f"$ {cmd}\n{output}".rstrip()


def _patch_commands(repo: Path) -> tuple[str, str, bool]:
    """(检查命令, 真实命令, 是否 git 工作树)。"""
    if (repo / ".git").exists():
        return "git apply --check", "git apply", True
    # -N（--forward）：已应用的补丁变成硬错误而不是静默反向；reject/备份不出仓库。
    flags = "-N --batch --no-backup-if-mismatch --reject-file=-"
    return f"patch --dry-run -p1 {flags}", f"patch -p1 {flags}", False


def _tree_snapshot(root: Path) -> dict[str, tuple]:
    """root 下的文件与链接快照（posix 相对路径 → 元组）。"""
    snapshot: dict[str, tuple] = {}
    for path in sorted(Path(root).rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            snapshot[rel] = ("link", os.readlink(path))
        elif path.is_file():
            snapshot[rel] = ("file", _sha256_file(path), _file_mode(path))
    return snapshot


def _backend_targets(repo: Path, patch: str, parsed: Mapping[str, Any], real_cmd: str) -> set[str]:
    """后端实际改动的路径集：在一次性副本里真跑，快照差必须等于解析结果。"""
    with repo_sandbox(repo) as sandbox:
        for rel in parsed:
            (sandbox / rel).parent.mkdir(parents=True, exist_ok=True)
        before = _tree_snapshot(sandbox)
        code, output = run_cmd(real_cmd, cwd=str(sandbox), input_text=patch)
        if code != 0:
            raise PatchApplyError(f"patch does not apply in the validation copy (exit {code}):\n{output}")
        after = _tree_snapshot(sandbox)
    changed = {rel for rel in set(before) | set(after) if before.get(rel) != after.get(rel)}
    if changed != set(parsed):
        raise PatchApplyError(
            "patch target mismatch between parser and backend: "
            f"parsed={sorted(parsed)} backend={sorted(changed)}"
        )
    return changed


# --------------------------------------------------------------------------- #
# 备份 / 恢复
# --------------------------------------------------------------------------- #


def _write_manifest(backup_dir: Path, manifest: Mapping[str, Any]) -> None:
    """原子回写清单（同目录暂存 + 替换）：半截清单绝不会被当成漂移基准（M2）。"""
    save_json_atomic(backup_dir, MANIFEST_FILE, manifest)


def _manifest_item(repo: Path, rel: str) -> dict:
    """写入前快照一个目标（类型 / sha256 / mode / 备份路径 / 需新建目录）。"""
    target = repo / rel
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise PatchApplyError(f"unsupported target type (not a regular file): {rel}")
    missing_dirs = []
    parent = Path(rel).parent
    while str(parent) not in ("", "."):
        if not (repo / parent).exists():
            missing_dirs.append(parent.as_posix())
        parent = parent.parent
    created_dirs = sorted(missing_dirs, key=lambda p: (p.count("/"), p))
    if target.is_file():
        return {
            "path": rel,
            "existed_before": True,
            "type": "regular",
            "sha256": _sha256_file(target),
            "backup": f"files/{rel}",
            "mode": _file_mode(target),
            "created_dirs": [],
        }
    return {
        "path": rel,
        "existed_before": False,
        "type": "new",
        "sha256": None,
        "backup": None,
        "mode": None,
        "created_dirs": created_dirs,
    }


def _verify_backup(backup: Path, item: Mapping[str, Any]) -> None:
    """备份必须与清单一致才可用于恢复。"""
    if not backup.is_file():
        raise PatchApplyError(f"backup missing: {backup}")
    digest = _sha256_file(backup)
    if digest != item["sha256"]:
        raise PatchApplyError(
            f"backup corrupted (sha256 mismatch): {backup} "
            f"(expected {item['sha256']}, got {digest})"
        )
    if _file_mode(backup) != int(item["mode"]):
        raise PatchApplyError(
            f"backup corrupted (mode mismatch): {backup} "
            f"(expected {oct(int(item['mode']))}, got {oct(_file_mode(backup))})"
        )


def _precheck_backups(backup_dir: Path, items: Sequence[Mapping[str, Any]]) -> list[str]:
    """在动任何目标之前校验**全部**备份（全有或全无）。"""
    errors: list[str] = []
    for item in items:
        if not item.get("existed_before"):
            continue
        try:
            _verify_backup(backup_dir / item["backup"], item)
        except (OSError, PatchApplyError) as exc:
            errors.append(f"{item['path']}: {exc}")
    return errors


def _record_applied_digests(repo: Path, items: Sequence[dict]) -> None:
    """把「apply 后」的 sha256 / mode 写回清单条目（漂移检测的基准，G05）。"""
    for item in items:
        target = repo / item["path"]
        if target.is_file() and not target.is_symlink():
            item["applied_sha256"] = _sha256_file(target)
            item["applied_mode"] = _file_mode(target)
        else:
            item["applied_sha256"] = None
            item["applied_mode"] = None


def _drifted_items(repo: Path, items: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """apply 之后又被外部修改的目标：`{相对路径: 说明}`（G05）。

    没有 `applied_sha256` 基准的条目（旧清单 / apply 中途失败）不参与判定。
    """
    drifted: dict[str, str] = {}
    for item in items:
        expected = item.get("applied_sha256")
        if expected is None:
            continue
        rel = str(item["path"])
        target = repo / rel
        if not target.is_file() or target.is_symlink():
            drifted[rel] = "目标在 apply 之后被删除或不再是普通文件"
            continue
        actual = _sha256_file(target)
        if actual != expected:
            drifted[rel] = f"内容在 apply 之后被修改（expected {str(expected)[:12]}…, got {actual[:12]}…）"
            continue
        mode = item.get("applied_mode")
        if isinstance(mode, int) and not _mode_matches(target, mode):
            drifted[rel] = f"权限位在 apply 之后被修改（expected {oct(mode)}, got {oct(_file_mode(target))}）"
    return drifted


def _restore_file(backup: Path, target: Path, item: Mapping[str, Any]) -> None:
    """从备份恢复单个文件：校验后才碰目标，内容经唯一临时文件原子替换。"""
    _verify_backup(backup, item)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.loop-restore-", suffix=".tmp", dir=str(target.parent)
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out, backup.open("rb") as src:
            shutil.copyfileobj(src, out)
        os.chmod(tmp, int(item["mode"]))
        if _sha256_file(tmp) != item["sha256"]:
            raise PatchApplyError(f"restored content mismatch for {item['path']}")
        if not _mode_matches(tmp, int(item["mode"])):
            raise PatchApplyError(f"restored mode mismatch for {item['path']}")
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _rollback(
    repo: Path, backup_dir: Path, items: Sequence[Mapping[str, Any]], *, force: bool = False
) -> list[str]:
    """按清单逆序撤销半完成的落地；返回错误字符串列表。

    与 revert 同一漂移口径（G05）：目标在 apply 之后又被改过时默认不覆盖，只登记错误
    （`force=True` 显式越过）。
    """
    bad_backups = _precheck_backups(backup_dir, items)
    if bad_backups:
        return bad_backups
    drifted = {} if force else _drifted_items(repo, items)
    errors: list[str] = [f"{rel}: {why}（拒绝覆盖，可用 force=True 越过）" for rel, why in sorted(drifted.items())]
    for item in reversed(items):
        if str(item["path"]) in drifted:
            continue
        target = repo / item["path"]
        try:
            if item["existed_before"]:
                _restore_file(backup_dir / item["backup"], target, item)
            else:
                if target.is_symlink() or target.exists():
                    target.unlink()
                for directory in reversed(item.get("created_dirs") or []):
                    try:
                        (repo / directory).rmdir()
                    except OSError:
                        pass
        except (OSError, PatchApplyError) as exc:
            errors.append(f"{item['path']}: {exc}")
    return errors


# --------------------------------------------------------------------------- #
# 公共 API
# --------------------------------------------------------------------------- #


def apply_patch(
    patch: str,
    repo: str | Path,
    *,
    backup_root: str | Path,
    declared_files: Sequence[str] | None = None,
    dry_run: bool = True,
    allow_write: bool = False,
    validate_copy: bool = True,
) -> PatchResult:
    """预览（dry_run）或落地一个补丁集。

    - `declared_files`：与补丁体目标集合必须一致（None = 空集）；
    - `dry_run=True`：只做解析、路径校验、`--check` 与副本试跑，不写仓库；
    - `dry_run=False` 需要 `allow_write=True`：备份 → 写入 → 失败整体回滚；
    - `backup_root`：备份与 manifest 的根目录（调用方放线程目录下）。

    调用方负责持锁（同一仓库的并发落地必须串行化）。
    """
    repo_path = Path(repo).expanduser().resolve()
    if not repo_path.is_dir():
        raise PatchApplyError(f"repository does not exist: {repo_path}")
    parsed = _validate_patch_for_apply(patch, declared_files)
    files = sorted(parsed)
    for rel in files:
        try:
            safe_repo_path(repo_path, rel)
        except ValueError as exc:
            raise PatchApplyError(str(exc)) from exc
        _assert_no_symlink(repo_path, rel)

    check_cmd, real_cmd, is_git = _patch_commands(repo_path)
    if not is_git:
        problem = patch_unavailable_reason()
        if problem:
            raise PatchApplyError(f"cannot apply patch: {problem}")
    code, output = _run_patch_cmd(check_cmd, repo_path, patch)
    if code != 0:
        raise PatchApplyError(f"patch does not apply cleanly (dry run failed):\n{output}")
    if validate_copy:
        # 解析器不自证：后端真实写入的目标集必须与解析结果一致。
        _backend_targets(repo_path, patch, parsed, real_cmd)
    if dry_run:
        return PatchResult(applied=False, dry_run=True, files=tuple(files), output=output)
    if not allow_write:
        raise PatchApplyError("allow_write is not enabled; refusing to write the repository")

    apply_id = _new_apply_id()
    backup_dir = Path(backup_root) / apply_id
    items = [_manifest_item(repo_path, rel) for rel in files]
    manifest: dict[str, Any] = {
        "apply_id": apply_id,
        "repo": str(repo_path),
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "items": items,
    }
    backup_dir.mkdir(parents=True, exist_ok=True)
    _write_manifest(backup_dir, manifest)

    # 阶段 1：备份。仓库尚未写入，坏备份在此中止，无需恢复。
    for item in items:
        if not item["existed_before"]:
            continue
        destination = backup_dir / item["backup"]
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(repo_path / item["path"], destination)
        _verify_backup(destination, item)

    # 阶段 2：真实写入；任何失败都按清单回滚。
    try:
        for item in items:
            for directory in item["created_dirs"]:
                (repo_path / directory).mkdir(parents=True, exist_ok=True)

        code, real_output = _run_patch_cmd(real_cmd, repo_path, patch)
        output = f"{output}\n{real_output}"
        if code != 0:
            raise PatchApplyError(f"patch application failed (exit {code}):\n{real_output}")

        for rel, (kind, mode) in parsed.items():
            if kind != "create" or mode not in MODE_TO_CHMOD:
                continue
            expected = MODE_TO_CHMOD[mode]
            target = repo_path / rel
            os.chmod(target, expected)
            if not _mode_matches(target, expected):
                raise PatchApplyError(
                    f"failed to set mode {oct(expected)} on {rel} (got {oct(_file_mode(target))})"
                )

        # 全部 apply 后处理（含 chmod）完成之后才记漂移基准：否则预期内的 chmod
        # 会被 revert / 回滚误判成外部修改（M1）。
        _record_applied_digests(repo_path, items)
        manifest["applied"] = True
        # 漂移基准必须可靠落盘（原子回写）：失败就 fail closed 并撤销已落地的写入，
        # 绝不留下「报告成功、revert 却跳过漂移检测」的清单（M2）。
        _write_manifest(backup_dir, manifest)
    except BaseException as exc:
        errors = _rollback(repo_path, backup_dir, items)
        if errors:
            raise PatchApplyError(
                f"apply failed ({exc}) and rollback was incomplete: {'; '.join(errors)}"
            ) from exc
        raise
    return PatchResult(
        applied=True,
        dry_run=False,
        files=tuple(files),
        output=output,
        backup_dir=backup_dir.resolve(),
        manifest=manifest,
    )


def _find_manifest(backup_root: Path, apply_id: str | None) -> Path:
    if apply_id is not None:
        manifest = backup_root / apply_id / MANIFEST_FILE
        if not manifest.is_file():
            raise PatchApplyError(f"backup manifest not found: {manifest}")
        return manifest
    candidates = sorted(backup_root.glob(f"*/{MANIFEST_FILE}"))
    if not candidates:
        raise PatchApplyError(f"no backup manifest under: {backup_root}")
    return candidates[-1]


def revert_patch(
    repo: str | Path,
    *,
    backup_root: str | Path,
    apply_id: str | None = None,
    dry_run: bool = True,
    allow_write: bool = False,
    force: bool = False,
) -> PatchResult:
    """从备份清单恢复仓库（`apply_id=None` 取最新一份清单）。

    与 apply 同一安全口径：清单里的路径必须仍在仓库内、不得穿符号链接、
    备份路径不得逃出备份目录；全部备份先校验再动手（全有或全无）。
    **漂移检测**（G05）：目标在 apply 之后又被修改时默认拒绝，`force=True` 显式越过。
    `dry_run=False` 需要 `allow_write=True`。调用方负责持锁。
    """
    repo_path = Path(repo).expanduser().resolve()
    if not repo_path.is_dir():
        raise PatchApplyError(f"repository does not exist: {repo_path}")
    backup_root_path = Path(backup_root).expanduser().resolve()
    manifest_path = _find_manifest(backup_root_path, apply_id)
    backup_dir = manifest_path.parent
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, Mapping):
        raise PatchApplyError(f"malformed backup manifest: {manifest_path}")
    if Path(manifest.get("repo", "")).expanduser().resolve() != repo_path:
        raise PatchApplyError(
            f"backup manifest belongs to another repository: {manifest.get('repo')!r}"
        )
    items = manifest.get("items") or []
    if not isinstance(items, list):
        raise PatchApplyError(f"malformed backup manifest items: {manifest_path}")
    files = [str(item["path"]) for item in items]
    for item in items:
        try:
            rel = check_rel_path(item["path"])
            safe_repo_path(repo_path, rel)
        except ValueError as exc:
            raise PatchApplyError(str(exc)) from exc
        _assert_no_symlink(repo_path, rel)
        if item.get("existed_before"):
            backup = (backup_dir / item["backup"]).resolve()
            if backup_dir != backup and backup_dir not in backup.parents:
                raise PatchApplyError(f"backup path escapes the backup directory: {item['backup']!r}")

    # 全有或全无：一个坏备份就在任何目标写入之前中止。
    bad_backups = _precheck_backups(backup_dir, items)
    if bad_backups:
        raise PatchApplyError("revert aborted before writing (bad backup): " + "; ".join(bad_backups))

    # 漂移检测（G05）：apply 之后的外部修改不得被静默覆盖（dry-run 同样报）。
    drifted = {} if force else _drifted_items(repo_path, items)
    if drifted:
        detail = "; ".join(f"{rel}: {why}" for rel, why in sorted(drifted.items()))
        raise PatchApplyError(
            f"revert refused: target(s) changed after apply (use force=True to override): {detail}"
        )

    if dry_run:
        return PatchResult(
            applied=bool(manifest.get("applied", False)),
            dry_run=True,
            files=tuple(files),
            output=f"would restore {len(files)} path(s) from {backup_dir}",
            backup_dir=backup_dir,
            manifest=manifest,
        )
    if not allow_write:
        raise PatchApplyError("allow_write is not enabled; refusing to write the repository")

    errors: list[str] = []
    for item in reversed(items):
        target = repo_path / item["path"]
        try:
            if item["existed_before"]:
                backup = backup_dir / item["backup"]
                if not backup.is_file():
                    raise PatchApplyError(f"missing backup file: {backup}")
                target.parent.mkdir(parents=True, exist_ok=True)
                _restore_file(backup, target, item)
            else:
                if target.is_symlink() or target.exists():
                    target.unlink()
                for directory in reversed(item.get("created_dirs") or []):
                    try:
                        (repo_path / directory).rmdir()
                    except OSError:
                        pass
        except (OSError, PatchApplyError) as exc:
            errors.append(f"{item['path']}: {exc}")
    if errors:
        raise PatchApplyError(f"revert failed: {'; '.join(errors)}")
    return PatchResult(
        applied=False,
        dry_run=False,
        files=tuple(files),
        output=f"revert: restored {len(files)} path(s) from {backup_dir}",
        backup_dir=backup_dir,
        manifest=manifest,
    )
