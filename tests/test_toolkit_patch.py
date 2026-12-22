"""toolkit：补丁解析、`patch -p1` 路径语义、安全落地与回滚。"""

from __future__ import annotations

import os
import stat

import pytest
from skip_reasons import MISSING_PATCH

from loop_graph_core.toolkit import (
    PatchApplyError,
    apply_patch,
    check_rel_path,
    find_patch,
    parse_patch,
    patch_real_path,
    patch_target_paths,
    revert_patch,
)

MODIFY = "--- a/a.txt\n+++ b/a.txt\n@@ -1 +1 @@\n-one\n+two\n"
CREATE = "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+hello\n"
DELETE = "--- a/a.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-one\n"

requires_patch = pytest.mark.skipif(find_patch() is None, reason=MISSING_PATCH)


# --- 解析 --------------------------------------------------------------------


def test_parse_plain_modify():
    entries = parse_patch(MODIFY)
    assert len(entries) == 1
    entry = entries[0]
    assert (entry.old_path, entry.new_path, entry.kind, entry.mode) == ("a/a.txt", "b/a.txt", "modify", None)


def test_parse_create_and_delete():
    create = parse_patch(CREATE)[0]
    assert (create.old_path, create.new_path, create.kind) == (None, "b/new.txt", "create")
    delete = parse_patch(DELETE)[0]
    assert (delete.old_path, delete.new_path, delete.kind) == ("a/a.txt", None, "delete")


def test_parse_git_extended_headers():
    rename = parse_patch(
        "diff --git a/old.txt b/new.txt\nsimilarity index 100%\n"
        "rename from old.txt\nrename to new.txt\n"
    )[0]
    assert (rename.kind, rename.old_path, rename.new_path) == ("rename", "old.txt", "new.txt")

    mode = parse_patch("diff --git a/x.sh b/x.sh\nold mode 100644\nnew mode 100755\n")[0]
    assert (mode.kind, mode.mode) == ("mode", "100755")

    binary = parse_patch(
        "diff --git a/x.bin b/x.bin\nnew file mode 100644\n"
        "index 0000000..e69de29\nGIT binary patch\nliteral 0\nHcmV?d00001\n"
    )[0]
    assert (binary.kind, binary.mode) == ("binary", "100644")


def test_hunk_content_is_not_mistaken_for_headers():
    entries = parse_patch("--- a/x.txt\n+++ b/x.txt\n@@ -1,2 +1,2 @@\n--- removed\n+++ added\n")
    assert len(entries) == 1
    assert entries[0].kind == "modify"


def test_patch_real_path_strips_p1():
    assert patch_real_path("a/src/x.py") == "src/x.py"
    assert patch_real_path("b/src/x.py") == "src/x.py"
    assert patch_real_path("other/x.py") == "x.py"
    assert patch_real_path("./x") == "x"
    assert patch_real_path("a/./x") == "x"
    assert patch_real_path("a//x") == "x"
    for bad in ("/etc/x", "//x", "C:/x", "c:x", "a/C:/x", "a/../../x", "x.py", "", "a/./"):
        with pytest.raises(ValueError):
            patch_real_path(bad)


def test_patch_target_paths():
    assert patch_target_paths(CREATE) == ["new.txt"]
    assert patch_target_paths("--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n") == ["x"]


def test_check_rel_path():
    assert check_rel_path("./a//b.txt") == "a/b.txt"
    for bad in ("/abs", "C:/x", "a/../../x", "", ".."):
        with pytest.raises(ValueError):
            check_rel_path(bad)


# --- 落地 / 回滚 ---------------------------------------------------------------


def make_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    return repo


@requires_patch
@pytest.mark.required("patch")
def test_apply_then_revert(tmp_path):
    repo = make_repo(tmp_path)
    backup_root = tmp_path / "backups"
    result = apply_patch(
        MODIFY + CREATE,
        repo,
        backup_root=backup_root,
        declared_files=["a.txt", "new.txt"],
        dry_run=False,
        allow_write=True,
    )
    assert result.applied is True
    assert (repo / "a.txt").read_text(encoding="utf-8") == "two\n"
    assert (repo / "new.txt").read_text(encoding="utf-8") == "hello\n"
    assert result.backup_dir is not None and result.backup_dir.is_dir()

    revert = revert_patch(
        repo,
        backup_root=backup_root,
        apply_id=result.backup_dir.name,
        dry_run=False,
        allow_write=True,
    )
    assert revert.applied is False
    assert (repo / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert not (repo / "new.txt").exists()


@requires_patch
def test_dry_run_does_not_write(tmp_path):
    repo = make_repo(tmp_path)
    result = apply_patch(MODIFY, repo, backup_root=tmp_path / "b", declared_files=["a.txt"])
    assert result.dry_run is True
    assert result.applied is False
    assert (repo / "a.txt").read_text(encoding="utf-8") == "one\n"


@requires_patch
def test_write_requires_allow_write(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(PatchApplyError):
        apply_patch(
            MODIFY, repo, backup_root=tmp_path / "b", declared_files=["a.txt"], dry_run=False
        )


@requires_patch
def test_refuses_delete_patch(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(PatchApplyError):
        apply_patch(DELETE, repo, backup_root=tmp_path / "b", declared_files=["a.txt"])


@requires_patch
def test_refuses_declared_mismatch(tmp_path):
    repo = make_repo(tmp_path)
    with pytest.raises(PatchApplyError):
        apply_patch(MODIFY, repo, backup_root=tmp_path / "b", declared_files=["other.txt"])


@requires_patch
def test_refuses_symlink_target(tmp_path):
    repo = make_repo(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("one\n", encoding="utf-8")
    (repo / "a.txt").unlink()
    os.symlink(outside, repo / "a.txt")
    with pytest.raises(PatchApplyError):
        apply_patch(MODIFY, repo, backup_root=tmp_path / "b", declared_files=["a.txt"])
    assert outside.read_text(encoding="utf-8") == "one\n"


@requires_patch
def test_corrupt_backup_aborts_revert(tmp_path):
    repo = make_repo(tmp_path)
    backup_root = tmp_path / "backups"
    result = apply_patch(
        MODIFY,
        repo,
        backup_root=backup_root,
        declared_files=["a.txt"],
        dry_run=False,
        allow_write=True,
    )
    assert result.backup_dir is not None
    backup_file = result.backup_dir / "files" / "a.txt"
    backup_file.write_text("tampered\n", encoding="utf-8")
    with pytest.raises(PatchApplyError):
        revert_patch(repo, backup_root=backup_root, apply_id=result.backup_dir.name, dry_run=False, allow_write=True)
    # 全量前置校验：坏备份 → 一个字节都不写。
    assert (repo / "a.txt").read_text(encoding="utf-8") == "two\n"


@requires_patch
def test_revert_refuses_external_drift(tmp_path):
    """G05：apply 之后的外部修改不被静默覆盖：默认拒绝，force=True 越过。"""
    import hashlib
    import json

    repo = make_repo(tmp_path)
    backup_root = tmp_path / "backups"
    result = apply_patch(
        MODIFY,
        repo,
        backup_root=backup_root,
        declared_files=["a.txt"],
        dry_run=False,
        allow_write=True,
    )
    assert result.backup_dir is not None
    manifest = json.loads((result.backup_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["applied"] is True
    # 清单的不变量是「apply 后实际落地现场的摘要」：从真实文件算，不硬编码字节
    # （Windows 上 patch 可能产出 CRLF，内容相同但字节不同）。
    landed = hashlib.sha256((repo / "a.txt").read_bytes()).hexdigest()
    assert manifest["items"][0]["applied_sha256"] == landed
    assert manifest["items"][0]["applied_mode"] == stat.S_IMODE((repo / "a.txt").stat().st_mode)

    (repo / "a.txt").write_text("externally edited\n", encoding="utf-8")
    with pytest.raises(PatchApplyError, match="changed after apply"):
        revert_patch(
            repo,
            backup_root=backup_root,
            apply_id=result.backup_dir.name,
            dry_run=False,
            allow_write=True,
        )
    assert (repo / "a.txt").read_text(encoding="utf-8") == "externally edited\n"  # 未被覆盖

    forced = revert_patch(
        repo,
        backup_root=backup_root,
        apply_id=result.backup_dir.name,
        dry_run=False,
        allow_write=True,
        force=True,
    )
    assert forced.applied is False
    assert (repo / "a.txt").read_text(encoding="utf-8") == "one\n"  # force 后恢复


@requires_patch
def test_revert_manifest_repo_mismatch(tmp_path):
    repo = make_repo(tmp_path)
    backup_root = tmp_path / "backups"
    result = apply_patch(
        MODIFY,
        repo,
        backup_root=backup_root,
        declared_files=["a.txt"],
        dry_run=False,
        allow_write=True,
    )
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(PatchApplyError):
        revert_patch(
            other,
            backup_root=backup_root,
            apply_id=result.backup_dir.name,
            dry_run=False,
            allow_write=True,
        )


#: 创建可执行文件（100755）的补丁：非 git 后端由 chmod 后处理补上权限位。
CREATE_EXEC = (
    "diff --git a/exec.sh b/exec.sh\n"
    "new file mode 100755\n"
    "--- /dev/null\n"
    "+++ b/exec.sh\n"
    "@@ -0,0 +1 @@\n"
    "+#!/bin/sh\n"
)


@requires_patch
def test_revert_succeeds_for_created_executable(tmp_path):
    """M1：漂移基准在 chmod 之后记录：普通 revert 不把预期 chmod 误判为漂移。"""
    repo = make_repo(tmp_path)
    backup_root = tmp_path / "backups"
    result = apply_patch(
        CREATE_EXEC,
        repo,
        backup_root=backup_root,
        declared_files=["exec.sh"],
        dry_run=False,
        allow_write=True,
    )
    assert result.backup_dir is not None
    assert (repo / "exec.sh").is_file()
    revert_patch(
        repo,
        backup_root=backup_root,
        apply_id=result.backup_dir.name,
        dry_run=False,
        allow_write=True,
    )
    assert not (repo / "exec.sh").exists()


@requires_patch
def test_revert_refuses_mode_drift(tmp_path):
    """M1：单独改权限位也是漂移：revert（含 dry-run）默认拒绝。"""
    repo = make_repo(tmp_path)
    backup_root = tmp_path / "backups"
    result = apply_patch(
        CREATE_EXEC,
        repo,
        backup_root=backup_root,
        declared_files=["exec.sh"],
        dry_run=False,
        allow_write=True,
    )
    assert result.backup_dir is not None
    target = repo / "exec.sh"
    drifted_mode = 0o444 if os.name == "nt" else 0o644
    os.chmod(target, drifted_mode)
    try:
        with pytest.raises(PatchApplyError, match="changed after apply"):
            revert_patch(
                repo,
                backup_root=backup_root,
                apply_id=result.backup_dir.name,
                dry_run=True,
            )
        with pytest.raises(PatchApplyError, match="changed after apply"):
            revert_patch(
                repo,
                backup_root=backup_root,
                apply_id=result.backup_dir.name,
                dry_run=False,
                allow_write=True,
            )
    finally:
        os.chmod(target, 0o644)  # 便于临时目录清理


@requires_patch
def test_manifest_write_failure_fails_closed(tmp_path, monkeypatch):
    """M2：最终清单回写失败不得报告成功落地：撤销已落地写入并报错。"""
    import loop_graph_core.toolkit.apply as apply_mod

    repo = make_repo(tmp_path)
    original = (repo / "a.txt").read_text(encoding="utf-8")
    real = apply_mod.save_json_atomic

    def failing(directory, name, data):
        if name == apply_mod.MANIFEST_FILE and data.get("applied"):
            raise OSError("manifest disk full")
        return real(directory, name, data)

    monkeypatch.setattr(apply_mod, "save_json_atomic", failing)
    with pytest.raises(OSError, match="manifest disk full"):
        apply_patch(
            MODIFY,
            repo,
            backup_root=tmp_path / "backups",
            declared_files=["a.txt"],
            dry_run=False,
            allow_write=True,
        )
    # 已落地的文件被回滚：不会留下「成功但缺漂移基准」的状态。
    assert (repo / "a.txt").read_text(encoding="utf-8") == original
