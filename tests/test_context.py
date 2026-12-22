"""context 原语测试：跨文件检索、大小/二进制跳过、对称截断、路径约束、文档索引与统一结构。"""

from __future__ import annotations

import os
import tracemalloc
from pathlib import Path

import pytest
from skip_reasons import PLATFORM_UNSUPPORTED

from loop_graph_core.context import (
    DocIndex,
    Match,
    PathEscapeError,
    Snippet,
    read_snippet,
    search_files,
)

DOC = """# 项目
intro

## 3. 会话
会话概述

### 3.2 存储
存储细节 needle here

## 4. 监控
监控说明
"""


def _write(path: Path, content: str | bytes) -> Path:
    """写测试文件（自动建父目录），返回路径。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _symlink_or_skip(target: Path, link: Path) -> None:
    """创建符号链接；平台 / 权限不允许时跳过（Windows 需开发者模式）。"""
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip(PLATFORM_UNSUPPORTED)


# --- search_files ------------------------------------------------------------


def test_search_files_cross_file_and_line_numbers(tmp_path):
    """跨文件命中：路径排序、行号 1-based、关键词大小写不敏感、非 include 后缀不读。"""
    _write(tmp_path / "a.py", "x = 1\nneedle = 2\n")
    _write(tmp_path / "sub" / "b.md", "first\nNEEDLE again\n")
    _write(tmp_path / "skip.bin", "needle")
    hits = search_files(tmp_path, "needle")
    assert [(hit.file, hit.line) for hit in hits] == [("a.py", 2), ("sub/b.md", 2)]
    assert hits[0].text == "needle = 2"


def test_search_files_limit(tmp_path):
    """超过 limit 即截断。"""
    _write(tmp_path / "a.py", "needle 1\nneedle 2\nneedle 3\n")
    assert len(search_files(tmp_path, "needle", limit=2)) == 2
    assert search_files(tmp_path, "needle", limit=0) == []


def test_search_files_include_filter(tmp_path):
    """include 覆盖默认后缀集合。"""
    _write(tmp_path / "a.py", "needle\n")
    _write(tmp_path / "a.md", "needle\n")
    hits = search_files(tmp_path, "needle", include=("*.md",))
    assert [hit.file for hit in hits] == ["a.md"]


def test_search_files_skips_large_and_binary(tmp_path):
    """超大文件与含 NUL 的二进制各一例：跳过且不报错。"""
    _write(tmp_path / "large.py", "needle\n" + "x" * 100)
    _write(tmp_path / "binary.py", b"needle\x00tail")
    _write(tmp_path / "ok.py", "needle\n")
    hits = search_files(tmp_path, "needle", max_file_bytes=50)
    assert [hit.file for hit in hits] == ["ok.py"]


def test_search_files_empty_keyword(tmp_path):
    """空关键词不做全仓倾倒，返回空列表。"""
    _write(tmp_path / "a.py", "anything\n")
    assert search_files(tmp_path, "") == []


def test_search_files_multi_root_aggregates_in_order(tmp_path):
    """根序列：按根顺序聚合、每根内按路径排序，命中带所属根；单根时 root 为 None。"""
    first = tmp_path / "first"
    second = tmp_path / "second"
    _write(first / "b.py", "needle b\n")
    _write(first / "a.py", "needle a\n")
    _write(second / "c.md", "needle c\n")
    hits = search_files([first, second], "needle")
    assert [(hit.file, hit.root) for hit in hits] == [
        ("a.py", str(first)),
        ("b.py", str(first)),
        ("c.md", str(second)),
    ]
    assert all(hit.root is None for hit in search_files(first, "needle"))


def test_search_files_multi_root_shares_limit(tmp_path):
    """多根共享总 limit：前面的根耗尽后不再检索后面的根；空根序列结果为空。"""
    first = tmp_path / "first"
    second = tmp_path / "second"
    _write(first / "a.py", "needle 1\nneedle 2\n")
    _write(second / "b.py", "needle 3\n")
    hits = search_files((first, second), "needle", limit=2)
    assert [hit.file for hit in hits] == ["a.py", "a.py"]
    assert search_files([], "needle") == []


def test_search_files_root_sequence_rejects_non_path(tmp_path):
    """根序列元素必须是 str / Path。"""
    with pytest.raises(TypeError):
        search_files([tmp_path, None], "needle")


# --- read_snippet ------------------------------------------------------------


def test_read_snippet_window_not_truncated(tmp_path):
    """窗口按 before / after 取，未超预算时 truncated=False。"""
    _write(tmp_path / "a.txt", "\n".join(f"L{i}" for i in range(1, 11)) + "\n")
    snip = read_snippet(tmp_path, "a.txt", 5, before=2, after=2)
    assert snip.snippet == "L3\nL4\nL5\nL6\nL7"
    assert snip.text == "L5"
    assert snip.line == 5
    assert not snip.truncated


def test_read_snippet_truncates_symmetrically(tmp_path):
    """超 max_chars 时以目标行为中心收缩：目标行保留、上下两侧都收缩、片段不超预算。"""
    lines = [f"line-{i:02d}" for i in range(1, 41)]
    lines[19] = "TARGET-" + "x" * 60
    _write(tmp_path / "long.txt", "\n".join(lines) + "\n")
    snip = read_snippet(tmp_path, "long.txt", 20, before=15, after=15, max_chars=200)
    assert snip.truncated
    assert "TARGET-" in snip.snippet
    assert len(snip.snippet) <= 200
    assert snip.text == lines[19]
    assert snip.line == 20
    parts = snip.snippet.split("\n")
    assert "line-01" not in snip.snippet  # 不是简单截头
    assert any(part.startswith("line-19") for part in parts)  # 目标行上方保留
    assert any(part.startswith("line-21") for part in parts)  # 目标行下方保留


def test_read_snippet_target_line_over_budget(tmp_path):
    """目标行本身超预算：只截目标行（行首 + 省略号），text 仍是原文。"""
    _write(tmp_path / "one.txt", "short\n" + "y" * 500 + "\n")
    snip = read_snippet(tmp_path, "one.txt", 2, max_chars=50)
    assert snip.truncated
    assert len(snip.snippet) <= 50
    assert snip.snippet.endswith("…")
    assert snip.text == "y" * 500


def test_read_snippet_clamps_beyond_eof(tmp_path):
    """请求行超过文件末尾：夹到最后一行，返回其窗口。"""
    _write(tmp_path / "a.txt", "one\ntwo\nthree\n")
    snip = read_snippet(tmp_path, "a.txt", 99, before=1, after=1)
    assert snip.line == 3
    assert snip.text == "three"
    assert snip.snippet == "two\nthree"


def test_read_snippet_empty_file(tmp_path):
    """空文件：空文本、空片段、未截断。"""
    _write(tmp_path / "empty.txt", "")
    snip = read_snippet(tmp_path, "empty.txt", 1)
    assert snip.text == ""
    assert snip.snippet == ""
    assert not snip.truncated


def test_read_snippet_missing_file(tmp_path):
    """不存在的文件抛 FileNotFoundError。"""
    with pytest.raises(FileNotFoundError):
        read_snippet(tmp_path, "nope.txt", 1)


def test_read_snippet_rejects_binary(tmp_path):
    """含 NUL 的二进制文件抛 ValueError。"""
    _write(tmp_path / "bin.txt", b"abc\x00def")
    with pytest.raises(ValueError):
        read_snippet(tmp_path, "bin.txt", 1)


def test_read_snippet_detects_nul_after_window(tmp_path):
    """窗口（after=0）之后的 NUL 也要发现：开头几行是普通文本不能蒙混过关。"""
    content = "\n".join(f"line {i}" for i in range(1, 11)) + "\n" + "boom\x00tail\n"
    _write(tmp_path / "late-nul.txt", content)
    with pytest.raises(ValueError):
        read_snippet(tmp_path, "late-nul.txt", 1, after=0)


def test_read_snippet_outside_window_memory_bounded(tmp_path):
    """窗口之后是超长无换行数据：分块扫描峰值内存有界；末尾 NUL 仍被拒绝。"""
    blob = "x" * (4 * 1024 * 1024)  # 4 MB 无换行
    _write(tmp_path / "huge-line.txt", "target\n" + blob)
    tracemalloc.start()
    try:
        snip = read_snippet(tmp_path, "huge-line.txt", 1, after=0)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert snip.text == "target"
    assert peak < 1_000_000  # 远小于 4 MB 的窗口外数据

    _write(tmp_path / "huge-line-nul.txt", "target\n" + blob + "\x00tail")
    with pytest.raises(ValueError):
        read_snippet(tmp_path, "huge-line-nul.txt", 1, after=0)


def test_read_snippet_separator_styles(tmp_path):
    """POSIX 与 Windows 分隔符都接受（统一规范化）。"""
    _write(tmp_path / "sub" / "b.txt", "hello\n")
    assert read_snippet(tmp_path, "sub/b.txt", 1).text == "hello"
    assert read_snippet(tmp_path, "sub\\b.txt", 1).text == "hello"


# --- 路径约束 ----------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "../outside.txt",
        "sub/../../outside.txt",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "C:relative.txt",
        "\\\\server\\share\\x.txt",
        "sub//double.txt",
        "./dot.txt",
    ],
)
def test_unsafe_paths_rejected(tmp_path, bad):
    """`../` 逃逸、绝对路径、盘符、UNC、空段 / `.` 段全部拒绝（ValueError 子类）。"""
    _write(tmp_path / "inside.txt", "x\n")
    with pytest.raises(PathEscapeError):
        read_snippet(tmp_path, bad, 1)
    with pytest.raises(ValueError):
        read_snippet(tmp_path, bad, 1)


def test_symlink_outside_root_rejected(tmp_path):
    """符号链接指向 root 外：read_snippet 拒绝，search_files 不跟随。"""
    root = tmp_path / "root"
    root.mkdir()
    outside = _write(tmp_path / "outside.txt", "secret\n")
    _symlink_or_skip(outside, root / "link.txt")
    with pytest.raises(PathEscapeError):
        read_snippet(root, "link.txt", 1)
    assert search_files(root, "secret") == []


def test_symlink_inside_root_allowed(tmp_path):
    """符号链接指向 root 内：按实际目标正常读取。"""
    real = _write(tmp_path / "real.txt", "hello\n")
    _symlink_or_skip(real, tmp_path / "alias.txt")
    snip = read_snippet(tmp_path, "alias.txt", 1)
    assert snip.text == "hello"
    assert snip.file == "alias.txt"


# --- DocIndex ----------------------------------------------------------------


def test_doc_index_sections_and_section(tmp_path):
    """标题路径逐级拼接；section 按子串命中，父节正文含子节；未命中返回 None。"""
    _write(tmp_path / "doc.md", DOC)
    index = DocIndex(tmp_path)
    assert index.sections() == [
        "# 项目",
        "# 项目 > ## 3. 会话",
        "# 项目 > ## 3. 会话 > ### 3.2 存储",
        "# 项目 > ## 4. 监控",
    ]
    body = index.section("3.2")
    assert body is not None and "存储细节" in body
    parent = index.section("3. 会话")
    assert parent is not None and "### 3.2 存储" in parent
    assert index.section("不存在") is None


def test_doc_index_search_paragraphs(tmp_path):
    """段落级命中：行号是段落起始行，text 是整段。"""
    _write(tmp_path / "doc.md", DOC)
    index = DocIndex(tmp_path)
    hits = index.search("needle")
    assert len(hits) == 1
    assert hits[0].file == "doc.md"
    assert hits[0].line == 8
    assert "存储细节 needle here" in hits[0].text
    assert index.search("needle", limit=0) == []


FENCED = """# 标题

正文一

```python
# fake
print(1)
```

## 小节

~~~text
# fake too
~~~

小节正文
"""


def test_doc_index_ignores_headings_in_fenced_code(tmp_path):
    """围栏代码块（反引号与波浪号）内的 '# fake' 不是标题：不污染标题路径、正文完整。"""
    _write(tmp_path / "doc.md", FENCED)
    index = DocIndex(tmp_path)
    assert index.sections() == ["# 标题", "# 标题 > ## 小节"]
    assert index.section("fake") is None
    section = index.section("小节")
    assert section is not None
    assert "# fake too" in section
    assert "小节正文" in section
    parent = index.section("标题")
    assert parent is not None
    assert "## 小节" in parent
    assert "小节正文" in parent


def test_doc_index_paragraphs_respect_fences(tmp_path):
    """段落级搜索同样共享围栏状态：代码块整体成段，'# fake' 不被当成标题块。"""
    _write(tmp_path / "doc.md", FENCED)
    index = DocIndex(tmp_path)
    starts = [hit.text.splitlines()[0] for hit in index.search("fake")]
    assert starts == ["```python", "~~~text"]


def test_doc_index_missing_root(tmp_path):
    """目录不存在：三个方法都平静返回空。"""
    index = DocIndex(tmp_path / "missing")
    assert index.sections() == []
    assert index.section("x") is None
    assert index.search("x") == []


def test_doc_index_multi_root(tmp_path):
    """根序列：search 命中带所属根，section 按根顺序取第一个命中。"""
    first = tmp_path / "first"
    second = tmp_path / "second"
    _write(first / "a.md", "# 根一\nneedle one\n")
    _write(second / "b.md", "# 根二\nneedle two\n")
    index = DocIndex([first, second])
    hits = index.search("needle")
    assert [(hit.file, hit.root) for hit in hits] == [("a.md", str(first)), ("b.md", str(second))]
    assert index.section("根二") == "needle two"
    assert index.section("根一") == "needle one"
    assert all(hit.root is None for hit in DocIndex(first).search("needle"))


def test_doc_index_section_first_root_wins_for_same_heading(tmp_path):
    """跨根同名标题：section 保持字符串接口，返回根顺序上的第一个命中。"""
    first = tmp_path / "first"
    second = tmp_path / "second"
    _write(first / "doc.md", "# 导航\n正文一\n")
    _write(second / "doc.md", "# 导航\n正文二\n")
    body = DocIndex([first, second]).section("导航")
    assert isinstance(body, str)
    assert body == "正文一"
    assert DocIndex([second, first]).section("导航") == "正文二"


# --- 统一结构 ----------------------------------------------------------------


def test_to_dict_key_sets_are_fixed():
    """to_dict 键集固定：Match 四键（单根时 root 为 None），Snippet 五键。"""
    match = Match(file="a.py", line=1, text="x")
    assert match.to_dict() == {"file": "a.py", "line": 1, "text": "x", "root": None}
    snippet = Snippet(file="a.py", line=1, text="x", snippet="x", truncated=False)
    assert set(snippet.to_dict()) == {"file", "line", "text", "snippet", "truncated"}


def test_real_results_share_unified_structure(tmp_path):
    """真实检索 / 片段结果都能 to_dict，且键集固定。"""
    _write(tmp_path / "a.py", "needle\n")
    hit = search_files(tmp_path, "needle")[0]
    assert hit.to_dict() == {"file": "a.py", "line": 1, "text": "needle", "root": None}
    snip = read_snippet(tmp_path, "a.py", 1)
    assert set(snip.to_dict()) == {"file", "line", "text", "snippet", "truncated"}
