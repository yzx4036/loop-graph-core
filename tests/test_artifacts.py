"""产物清单：扫描排除项、提交清单、路径逃逸拒绝。"""

from __future__ import annotations

import os

import pytest

from loop_graph_core.artifacts import (
    ArtifactPathError,
    collect_artifacts,
    resolve_artifact,
    write_manifest,
)


def make_thread(tmp_path):
    thread = tmp_path / "thread"
    thread.mkdir()
    (thread / "report.md").write_text("report", encoding="utf-8")
    (thread / "sub").mkdir()
    (thread / "sub" / "a.json").write_text("{}", encoding="utf-8")
    # 元数据 / 运行目录 / 隐藏文件 / 链接：都不进清单。
    (thread / "state.json").write_text("{}", encoding="utf-8")
    (thread / "failure.json").write_text("{}", encoding="utf-8")
    (thread / "artifacts.json").write_text("{}", encoding="utf-8")
    (thread / ".lock").write_text("", encoding="utf-8")
    (thread / "iterations" / "1").mkdir(parents=True)
    (thread / "iterations" / "1" / "state.json").write_text("{}", encoding="utf-8")
    (thread / ".tmp" / "node").mkdir(parents=True)
    (thread / ".tmp" / "node" / "partial.json").write_text("{}", encoding="utf-8")
    (thread / ".hidden").write_text("x", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    os.symlink(outside, thread / "link.txt")
    return thread


def test_collect_excludes_metadata_and_links(tmp_path):
    thread = make_thread(tmp_path)
    assert collect_artifacts(thread) == {
        "report.md": "report.md",
        "sub/a.json": "sub/a.json",
    }


def test_write_manifest_defaults_to_scan(tmp_path):
    thread = make_thread(tmp_path)
    path = write_manifest(thread)
    assert path == thread / "artifacts.json"
    assert '"report.md"' in path.read_text(encoding="utf-8")


def test_resolve_artifact_rejects_escape(tmp_path):
    thread = tmp_path / "thread"
    thread.mkdir()
    assert resolve_artifact(thread, "ok.txt") == (thread / "ok.txt").resolve()
    for bad in ("../x", "/abs", "a/../../x", ""):
        with pytest.raises(ArtifactPathError):
            resolve_artifact(thread, bad)


def test_resolve_artifact_rejects_windows_reserved_names(tmp_path):
    """S03（#48）：产物名同样拒绝保留设备名与结尾点（全平台可移植）。"""
    thread = tmp_path / "thread"
    thread.mkdir()
    for bad in ("nul", "sub/CON.json", "dir./x", "x "):
        with pytest.raises(ArtifactPathError):
            resolve_artifact(thread, bad)


def test_resolve_artifact_rejects_superscript_device_names(tmp_path):
    """M2（#48 二轮）：COM¹/²/³、LPT¹/²/³ 也是 Windows 保留名。"""
    thread = tmp_path / "thread"
    thread.mkdir()
    for bad in ("COM¹", "COM².txt", "COM³", "LPT¹", "LPT².log", "LPT³"):
        with pytest.raises(ArtifactPathError):
            resolve_artifact(thread, bad)
    assert resolve_artifact(thread, "normal.txt") == (thread / "normal.txt").resolve()


def test_export_artifacts(tmp_path):
    from loop_graph_core.artifacts import export_artifacts

    thread = make_thread(tmp_path)
    out = tmp_path / "export"
    exported = export_artifacts(thread, out)
    assert exported == {"report.md": "report.md", "sub/a.json": "sub/a.json"}
    assert (out / "report.md").read_text(encoding="utf-8") == "report"
    assert (out / "sub" / "a.json").is_file()

    only = tmp_path / "only"
    assert export_artifacts(thread, only, names=["report.md"]) == {"report.md": "report.md"}
    assert not (only / "sub").exists()
    with pytest.raises(ArtifactPathError):
        export_artifacts(thread, only, names=["missing.md"])
