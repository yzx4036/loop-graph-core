"""框架工具链：外部命令、仓库读写、补丁解析与安全落地。

分模块：

- `process`：`run_cmd`（超时 / 退出码 / 输出截尾）；
- `repo`：`safe_repo_path`、有界读取、`grep_repo`、`repo_sandbox`；
- `patch`：unified diff 解析、`patch -p1` 路径语义、系统 `patch` 探测；
- `apply`：`apply_patch` / `revert_patch`（备份清单、全量校验、原子恢复）。

工具链不依赖图与线程存储；下游的节点可以把它们当普通函数调用。
"""

from __future__ import annotations

from .apply import PatchApplyError, PatchResult, apply_patch, revert_patch
from .patch import (
    PatchEntry,
    check_rel_path,
    find_patch,
    parse_patch,
    patch_real_path,
    patch_target_paths,
    patch_unavailable_reason,
)
from .process import DEFAULT_TIMEOUT, run_cmd
from .repo import extract_keywords, grep_repo, read_text, repo_sandbox, safe_repo_path

__all__ = [
    "DEFAULT_TIMEOUT",
    "PatchApplyError",
    "PatchEntry",
    "PatchResult",
    "apply_patch",
    "check_rel_path",
    "extract_keywords",
    "find_patch",
    "grep_repo",
    "parse_patch",
    "patch_real_path",
    "patch_target_paths",
    "patch_unavailable_reason",
    "read_text",
    "repo_sandbox",
    "revert_patch",
    "run_cmd",
    "safe_repo_path",
]
