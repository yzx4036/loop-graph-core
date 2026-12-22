"""toolkit/repo：路径约束、有界读取、grep 与一次性沙箱副本（审计 T01：该模块此前无测试）。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from loop_graph_core.toolkit.repo import (
    MAX_READ_BYTES,
    extract_keywords,
    grep_repo,
    read_text,
    repo_sandbox,
    safe_repo_path,
)


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "README.md").write_text("hello Loop GRAPH\nsecond line\n", encoding="utf-8")
    (repo / "pkg" / "mod.py").write_text("def target():\n    return 'Target'\n", encoding="utf-8")
    (repo / ".git").mkdir()
    (repo / ".git" / "config").write_text("target inside git dir\n", encoding="utf-8")
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__" / "x.pyc").write_text("target cached\n", encoding="utf-8")
    (repo / "image.png").write_bytes(b"target binary")
    return repo


# --- safe_repo_path ------------------------------------------------------------


def test_safe_repo_path_inside(tmp_path):
    repo = _make_repo(tmp_path)
    assert safe_repo_path(repo, "pkg/mod.py") == (repo / "pkg" / "mod.py").resolve()
    assert safe_repo_path(repo, ".") == repo.resolve()


def test_safe_repo_path_rejects_escape(tmp_path):
    repo = _make_repo(tmp_path)
    with pytest.raises(ValueError, match="escapes repository root"):
        safe_repo_path(repo, "../outside.txt")


def test_safe_repo_path_rejects_symlink_escape(tmp_path):
    repo = _make_repo(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    try:
        os.symlink(outside, repo / "link.txt")
    except (OSError, NotImplementedError):
        pytest.skip("平台不支持创建符号链接")
    with pytest.raises(ValueError, match="escapes repository root"):
        safe_repo_path(repo, "link.txt")


# --- read_text -----------------------------------------------------------------


def test_read_text_missing_returns_empty(tmp_path):
    assert read_text(tmp_path / "missing.txt") == ""
    assert read_text(tmp_path) == ""  # 目录不是文件


def test_read_text_is_bounded_and_replaces_invalid_bytes(tmp_path):
    path = tmp_path / "big.txt"
    path.write_bytes(b"a" * (MAX_READ_BYTES + 10))
    assert len(read_text(path)) == MAX_READ_BYTES  # 只读上限内的字节

    bad = tmp_path / "bad.txt"
    bad.write_bytes(b"ok \xff\xfe end")
    assert read_text(bad) == "ok \ufffd\ufffd end"  # 非法字节替换，不抛异常


# --- grep_repo -----------------------------------------------------------------


def test_grep_repo_finds_matches_case_insensitively(tmp_path):
    repo = _make_repo(tmp_path)
    hits = grep_repo(repo, "target")
    # file 是 str(相对路径)：Windows 上是反斜杠，比较时归一化。
    files = {hit["file"].replace("\\", "/") for hit in hits}
    assert "pkg/mod.py" in files
    assert "README.md" not in files  # README 里没有 target
    assert all(isinstance(hit["line"], int) and hit["line"] >= 1 for hit in hits)
    # 文本被 strip + 截断
    assert all(hit["text"] == hit["text"].strip() for hit in hits)


def test_grep_repo_skips_git_pycache_and_binary_files(tmp_path):
    repo = _make_repo(tmp_path)
    hits = grep_repo(repo, "target")
    files = {hit["file"] for hit in hits}
    assert not any(name.startswith(".git") for name in files)
    assert not any(name.startswith("__pycache__") for name in files)
    assert "image.png" not in files


def test_grep_repo_respects_limit(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "many.txt").write_text("\n".join("needle" for _ in range(50)), encoding="utf-8")
    assert len(grep_repo(repo, "needle", limit=5)) == 5


def test_grep_repo_invalid_regex_falls_back_to_literal(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("value (unclosed\n", encoding="utf-8")
    hits = grep_repo(repo, "(unclosed")  # 非法正则：按字面量搜索
    assert [hit["file"] for hit in hits] == ["a.txt"]


def test_grep_repo_skips_oversized_file(tmp_path, monkeypatch):
    import loop_graph_core.toolkit.repo as repo_mod

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "big.txt").write_text("target " * 10, encoding="utf-8")
    monkeypatch.setattr(repo_mod, "MAX_GREP_BYTES", 5)
    assert grep_repo(repo, "target") == []


def test_grep_repo_skips_unreadable_file(tmp_path, monkeypatch):
    import loop_graph_core.toolkit.repo as repo_mod

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.txt").write_text("target", encoding="utf-8")

    def unreadable(path, limit=0):
        raise OSError("denied")

    monkeypatch.setattr(repo_mod, "read_text", unreadable)
    assert grep_repo(repo, "target") == []


def test_grep_repo_skips_symlink_outside_root(tmp_path):
    repo = _make_repo(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("target outside\n", encoding="utf-8")
    try:
        os.symlink(outside, repo / "outside-link.txt")
    except (OSError, NotImplementedError):
        pytest.skip("平台不支持创建符号链接")
    files = {hit["file"] for hit in grep_repo(repo, "target")}
    assert "outside-link.txt" not in files


# --- extract_keywords ----------------------------------------------------------


def test_extract_keywords_filters_stopwords_and_duplicates():
    keywords = extract_keywords("The error in Session.session() and the Session is broken", limit=3)
    assert keywords == ["session", "broken"]  # 停用词与重复都去掉，保序


def test_extract_keywords_limit_and_empty():
    assert extract_keywords("") == []
    assert extract_keywords("alpha beta gamma", limit=2) == ["alpha", "beta"]


# --- repo_sandbox ---------------------------------------------------------------


def test_repo_sandbox_copies_without_git_and_cleans_up(tmp_path):
    repo = _make_repo(tmp_path)
    with repo_sandbox(repo, ignore=("ignored-dir",)) as sandbox:
        assert sandbox.is_dir()
        assert (sandbox / "pkg" / "mod.py").is_file()
        assert not (sandbox / ".git").exists()  # .git 不复制
        assert not (sandbox / "__pycache__").exists()
        (sandbox / "written.txt").write_text("sandbox only", encoding="utf-8")
        captured = sandbox
    assert not captured.exists()  # 退出时清理
    assert not (repo / "written.txt").exists()  # 原仓库不受影响


def test_repo_sandbox_requires_directory(tmp_path):
    with pytest.raises(ValueError, match="not a directory"), repo_sandbox(tmp_path / "missing"):
        pass
