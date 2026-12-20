"""patch 子命令：在临时小仓库演示解析、沙箱预览、apply 与 revert。"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch as mock_patch

from loop_graph_core.cli import emit_json, runtime_error
from loop_graph_core.toolkit import apply as apply_module
from loop_graph_core.toolkit.apply import PatchApplyError, apply_patch, revert_patch
from loop_graph_core.toolkit.patch import parse_patch, patch_target_paths

from ..common import SubParsers


def _demo_patch(line_ending: str) -> str:
    """生成 LF 头部与匹配目标文件换行的 hunk 内容行。"""
    content_cr = "\r" if line_ending == "crlf" else ""
    return (
        "--- a/notes.txt\n"
        "+++ b/notes.txt\n"
        "@@ -1 +1 @@\n"
        f"-before{content_cr}\n"
        f"+after{content_cr}\n"
    )


def _patch_commands_with_platform_eol(repo: Path, original, *, newline: str) -> tuple[str, str, bool]:
    """GNU patch 的二进制模式保留混合行结束；macOS BSD patch 用标准模式。"""
    check_cmd, real_cmd, is_git = original(repo)
    if newline == "crlf" and sys.platform != "darwin" and not is_git and check_cmd.startswith("patch "):
        return f"{check_cmd} --binary", f"{real_cmd} --binary", is_git
    return check_cmd, real_cmd, is_git


def _run_cmd_bytes(
    cmd: str,
    cwd: str | None = None,
    timeout: int = 300,
    input_text: str | None = None,
) -> tuple[int, str]:
    """以原始 UTF-8 字节喂补丁，避免 Windows text mode 改写混合行结束。"""
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            check=False,
            cwd=cwd,
            capture_output=True,
            input=input_text.encode("utf-8") if input_text is not None else None,
            timeout=timeout,
        )
        output = (proc.stdout or b"") + (proc.stderr or b"")
        return proc.returncode, output.decode("utf-8", "replace")[-20_000:]
    except subprocess.TimeoutExpired:
        return 124, f"timeout after {timeout}s: {cmd}"
    except OSError as exc:
        return 127, f"failed to run {cmd!r}: {exc}"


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

            patch_text = _demo_patch(args.newline)
            entries = parse_patch(patch_text)
            targets = patch_target_paths(patch_text)
            original_patch_commands = apply_module._patch_commands
            with mock_patch.object(
                apply_module,
                "_patch_commands",
                side_effect=lambda path: _patch_commands_with_platform_eol(
                    path, original_patch_commands, newline=args.newline
                ),
            ), mock_patch.object(
                apply_module,
                "run_cmd",
                side_effect=_run_cmd_bytes,
            ):
                preview = apply_patch(
                    patch_text,
                    repo,
                    backup_root=backup_root,
                    declared_files=targets,
                    dry_run=True,
                )
                applied = apply_patch(
                    patch_text,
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
