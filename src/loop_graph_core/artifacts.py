"""线程产物清单：收集、提交清单、解析产物路径。

`artifacts.json` 是线程的「产物提交点」：先写全部产物，再写清单，最后更新 state。
清单从线程目录**扫描**而不是信任 state，保证「含先前全部产物」；`resolve_artifact`
与写侧共用 `store.safe_path`，任何逃逸（绝对路径 / `..` / 符号链接）都拒绝。

提取自 game-design-workbench `graph/nodes/finalize.py` 的 `collect_artifacts` 与
`graph/nodes/common.py` 的 `resolve_thread_artifact`；文件名与排除项改为模块参数。
"""

from __future__ import annotations

import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .errors import StorageFailure
from .store import (
    FAILURE_FILE,
    ITERATIONS_SUBDIR,
    LOCK_FILE,
    STATE_FILE,
    TMP_SUBDIR,
    UnsafePathError,
    safe_path,
    save_json_atomic,
    trusted_root,
)

#: 产物清单文件名。
ARTIFACTS_FILE = "artifacts.json"
#: 清单不收录的文件：检查点、线程锁、失败快照与清单自身。
DEFAULT_EXCLUDED_FILES = frozenset({STATE_FILE, LOCK_FILE, FAILURE_FILE, ARTIFACTS_FILE})
#: 运行元数据目录：迭代快照与节点暂存区不是业务产物。
DEFAULT_EXCLUDED_DIRS = frozenset({ITERATIONS_SUBDIR, TMP_SUBDIR})


class ArtifactPathError(RuntimeError, StorageFailure):
    """artifacts 里的路径逃出线程目录（绝对路径 / `..` / 符号链接）。"""


def resolve_artifact(directory: Path, relative: str) -> Path:
    """把产物相对路径解析到线程目录内；任何逃逸都抛 `ArtifactPathError`。"""
    try:
        return safe_path(directory, relative)
    except UnsafePathError as exc:
        raise ArtifactPathError(str(exc)) from exc


def collect_artifacts(
    directory: Path,
    *,
    excluded_files: frozenset[str] = DEFAULT_EXCLUDED_FILES,
    excluded_dirs: frozenset[str] = DEFAULT_EXCLUDED_DIRS,
    skip_hidden: bool = True,
) -> dict[str, str]:
    """线程目录内全部产物：`相对路径 -> 相对路径`，按名排序。

    - 排除 `excluded_files`、`excluded_dirs` 下的内容；
    - `skip_hidden=True` 时排除任一路径组件以 `.` 开头的文件（暂存 / 隐藏临时文件）；
    - 只收录真实普通文件：符号链接（可能指向目录外）一律拒绝。
    """
    manifest: dict[str, str] = {}
    root = trusted_root(Path(directory))
    if not root.exists():
        return manifest
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if relative.parts and relative.parts[0] in excluded_dirs:
            continue
        if skip_hidden and any(part.startswith(".") for part in relative.parts):
            continue
        if relative.as_posix() in excluded_files:
            continue
        # 先判链接再判文件：指向文件的链接 is_file() 也为真。
        if path.is_symlink() or not path.is_file():
            continue
        manifest[relative.as_posix()] = relative.as_posix()
    return manifest


def write_manifest(
    directory: Path,
    manifest: Mapping[str, Any] | None = None,
    *,
    name: str = ARTIFACTS_FILE,
) -> Path:
    """原子写产物清单（缺省现扫目录）；返回清单路径。

    调用方应把它作为最后一个提交动作（清单出现 = 产物齐全）。
    """
    payload = dict(manifest) if manifest is not None else collect_artifacts(directory)
    return save_json_atomic(directory, name, payload)


def export_artifacts(
    directory: Path,
    out: Path,
    *,
    names: Sequence[str] | None = None,
) -> dict[str, str]:
    """把线程产物复制到 `out`（保留相对路径），返回导出的清单。

    `names` 给定时只导出这些产物，缺任何一个都抛 `ArtifactPathError`；
    目标路径同样经 `safe_path` 校验（不允许逃出 out）。
    """
    manifest = collect_artifacts(directory)
    if names is not None:
        missing = sorted(set(names) - set(manifest))
        if missing:
            raise ArtifactPathError(f"产物不存在：{missing}")
        manifest = {name: manifest[name] for name in names}
    for relative in manifest:
        source = resolve_artifact(directory, relative)
        target = resolve_artifact(out, relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    return manifest
