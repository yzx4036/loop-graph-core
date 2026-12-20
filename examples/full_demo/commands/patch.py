"""patch 子命令：在临时小仓库演示解析、沙箱预览、apply 与 revert。"""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path

from loop_graph_core.cli import emit_json, runtime_error
from loop_graph_core.toolkit.apply import PatchApplyError, apply_patch, revert_patch
from loop_graph_core.toolkit.patch import parse_patch, patch_target_paths

from ..common import SubParsers

_DEMO_PATCH = """--- a/notes.txt
+++ b/notes.txt
@@ -1 +1 @@
-before
+after
"""


def _cmd_run(args: argparse.Namespace) -> int:
    """运行一次完整的临时补丁生命周期，并确认回滚后文件逐字节恢复。"""
    try:
        with tempfile.TemporaryDirectory(prefix="full-demo-patch-") as temp:
            root = Path(temp)
            repo = root / "repo"
            repo.mkdir()
            target = repo / "notes.txt"
            original_bytes = b"before\r\n" if args.newline == "crlf" else b"before\n"
            target.write_bytes(original_bytes)
            backup_root = root / "backups"

            entries = parse_patch(_DEMO_PATCH)
            targets = patch_target_paths(_DEMO_PATCH)
            preview = apply_patch(
                _DEMO_PATCH,
                repo,
                backup_root=backup_root,
                declared_files=targets,
                dry_run=True,
            )
            applied = apply_patch(
                _DEMO_PATCH,
                repo,
                backup_root=backup_root,
                declared_files=targets,
                dry_run=False,
                allow_write=True,
            )
            after_apply = target.read_text(encoding="utf-8")
            if applied.backup_dir is None:
                raise PatchApplyError("apply 未生成回滚备份")
            reverted = revert_patch(
                repo,
                backup_root=backup_root,
                apply_id=applied.backup_dir.name,
                dry_run=False,
                allow_write=True,
            )
            restored_bytes = target.read_bytes()
            restored = restored_bytes == original_bytes
            if not restored:
                raise PatchApplyError(
                    f"revert 后文件未按字节恢复：expected={original_bytes!r}, actual={restored_bytes!r}"
                )
            emit_json(
                {
                    "status": "ok",
                    "parsed": [
                        {
                            "kind": entry.kind,
                            "old_path": entry.old_path,
                            "new_path": entry.new_path,
                        }
                        for entry in entries
                    ],
                    "targets": targets,
                    "preview": {"dry_run": preview.dry_run, "files": list(preview.files)},
                    "apply": {"applied": applied.applied, "content": after_apply},
                    "revert": {"applied": reverted.applied, "restored": restored},
                }
            )
    except (OSError, PatchApplyError, ValueError) as exc:
        return runtime_error(str(exc))
    return 0


def register(subparsers: SubParsers) -> None:
    """注册在临时目录中运行的补丁往返演示。"""
    group = subparsers.add_parser("patch", help="补丁解析 / 预览 / apply / revert（迭代 15 已实现）")
    sub = group.add_subparsers(dest="patch_command", required=True)
    run = sub.add_parser("run", help="临时仓库补丁往返演示")
    run.add_argument("--newline", choices=("lf", "crlf"), default="lf")
    run.set_defaults(func=_cmd_run)
