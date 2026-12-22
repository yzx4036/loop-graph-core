"""上下文检索原语（#11）：把项目文本安全地喂给 LLM。

三个部件：

- `search_files`：关键词跨文件检索文本行（有界读取，跳过超大 / 二进制文件）；
- `read_snippet`：按行号读片段，超长时以目标行为中心对称收缩；
- `DocIndex`：markdown 文档索引（标题路径、按标题取段落、段落级搜索）。

根口径：`search_files` / `DocIndex` 的 root 允许单个根或根序列；多根时按根
顺序逐个检索并聚合（每根内仍按路径排序），命中带 `root` 字段标识所属根，
单根行为与旧版一致（`root` 为 None）。

路径口径：相对路径先过 `_normalize_rel`（拒绝绝对路径 / 盘符 / UNC /
空段 / `.` / `..`），再复用 `toolkit.repo.safe_repo_path` 做 `resolve()`
之后的「仍在 root 内」复检；符号链接按实际目标读，目标越界即拒绝。
只读文本（utf-8 `errors="replace"`），不执行任何命令。
"""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import ConfigFailure
from .toolkit.repo import safe_repo_path

#: `search_files` 默认检索的文件名模式（只看常见文本后缀；空序列表示不过滤）。
DEFAULT_INCLUDE: tuple[str, ...] = ("*.py", "*.md", "*.txt", "*.json", "*.toml", "*.yaml", "*.yml")
#: `search_files` 的单文件读取上限（字节）。
DEFAULT_MAX_FILE_BYTES = 1_000_000
#: `DocIndex` 的单文档读取上限（字节）。
MAX_DOC_BYTES = 1_000_000
#: 目标行本身超预算时放在行尾的省略号。
_ELLIPSIS = "…"
#: 窗口之后做 NUL 检测的分块大小（字符）：不构造长行，内存不随窗口外最长行增长。
_NUL_CHUNK = 64 * 1024
#: 盘符前缀（`C:` 与 `C:foo` 都算）。
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
#: markdown 标题行：`#` 到 `######`，允许收尾 `#`。
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
#: markdown 围栏代码块起始行：最多 3 个缩进 + ≥3 个反引号或波浪号 + 信息串。
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


class PathEscapeError(ValueError, ConfigFailure):
    """相对路径不合法或逃出 root（绝对路径 / 盘符 / UNC / `..` / 符号链接解析后越界）。"""


@dataclass(frozen=True)
class Match:
    """一处文本命中：`file` 是相对 root 的 POSIX 路径，`line` 是 1-based 行号。

    `root` 只在多根检索时填充（该命中所属的根，`str(Path)` 形式）；
    单根检索保持 None，旧调用方的字段语义不变。
    """

    file: str
    line: int
    text: str
    root: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """固定键集：`file` / `line` / `text` / `root`。"""
        return {"file": self.file, "line": self.line, "text": self.text, "root": self.root}


@dataclass(frozen=True)
class Snippet:
    """一处片段：`text` 是目标行原文，`snippet` 是带上下文的窗口（超长时已对称收缩）。"""

    file: str
    line: int
    text: str
    snippet: str
    truncated: bool

    def to_dict(self) -> dict[str, Any]:
        """固定键集：`file` / `line` / `text` / `snippet` / `truncated`。"""
        return {
            "file": self.file,
            "line": self.line,
            "text": self.text,
            "snippet": self.snippet,
            "truncated": self.truncated,
        }


# --- 路径与读取 ---------------------------------------------------------------


def _normalize_rel(rel: str) -> str:
    """校验并规范化相对路径（统一成 `/` 分隔）；非法抛 `PathEscapeError`。"""
    if not isinstance(rel, str) or not rel.strip():
        raise PathEscapeError(f"路径必须是非空字符串：{rel!r}")
    normalized = rel.replace("\\", "/")
    if normalized.startswith("/") or _DRIVE_RE.match(normalized):
        raise PathEscapeError(f"禁止绝对路径 / 盘符 / UNC：{rel!r}")
    if any(part in ("", ".", "..") for part in normalized.split("/")):
        raise PathEscapeError(f"路径必须是规范化的相对路径（禁止空段 / . / ..）：{rel!r}")
    return normalized


def _safe_relative(root: str | Path, rel: str) -> Path:
    """把 `rel` 解析成 root 内的真实路径（符号链接解析后复检）；越界抛 `PathEscapeError`。"""
    normalized = _normalize_rel(rel)
    try:
        return safe_repo_path(root, normalized)
    except ValueError as exc:
        raise PathEscapeError(f"路径逃出根目录：{rel!r}（{exc}）") from exc


def _text_lines(text: str) -> list[str]:
    """按 `\\n` / `\\r\\n` / `\\r` 切行（与文件迭代一致，末尾换行不产生空行）。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _normalize_roots(
    root: str | Path | Sequence[str | Path],
) -> tuple[tuple[Path, ...], bool]:
    """规范化检索根：返回（根元组, 是否多根模式）。

    单个 str / Path 视为单根（与旧版行为一致）；序列视为多根，保持给定顺序，
    空序列得到空元组（检索结果为空）。序列元素必须是 str / Path。
    """
    if isinstance(root, (str, os.PathLike)):
        return (Path(root),), False
    if isinstance(root, Sequence) and not isinstance(root, (bytes, bytearray)):
        roots: list[Path] = []
        for item in root:
            if not isinstance(item, (str, os.PathLike)):
                raise TypeError(f"根必须是字符串或 Path：{item!r}")
            roots.append(Path(item))
        return tuple(roots), True
    raise TypeError(f"root 必须是单个根或根序列：{root!r}")


def _iter_files(root: str | Path, include: Sequence[str]) -> Iterator[tuple[Path, str]]:
    """遍历 root 下的普通文件：yield（真实路径, 相对 POSIX 路径）。

    符号链接解析后仍须落在 root 内，否则跳过；`include` 按文件名大小写不敏感
    匹配，空序列表示不过滤。目录不存在时什么都不产出。
    """
    base = Path(root).resolve()
    if not base.is_dir():
        return
    patterns = tuple(pattern.lower() for pattern in include)
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        resolved = path.resolve()
        if base != resolved and base not in resolved.parents:
            continue
        if patterns and not any(fnmatch.fnmatch(path.name.lower(), pattern) for pattern in patterns):
            continue
        yield resolved, path.relative_to(base).as_posix()


def _read_bounded(path: Path, max_bytes: int) -> str | None:
    """有界读文本：超上限、二进制（含 NUL）或读失败返回 None，否则 utf-8 解码（坏字节替换）。"""
    try:
        if path.stat().st_size > max_bytes:
            return None
        with path.open("rb") as handle:
            data = handle.read(max_bytes + 1)
    except OSError:
        return None
    if len(data) > max_bytes or b"\x00" in data:
        return None
    return data.decode("utf-8", errors="replace")


# --- 关键词检索 ---------------------------------------------------------------


def search_files(
    root: str | Path | Sequence[str | Path],
    keyword: str,
    *,
    include: Sequence[str] = DEFAULT_INCLUDE,
    limit: int = 50,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
) -> list[Match]:
    """在 root 下的文本文件里找含 `keyword` 的行（大小写不敏感子串）。

    - `root` 允许单个根或根序列：多根时按根顺序逐个检索并聚合（每根内按路径
      排序），命中带 `root`（所属根），`limit` 是跨根共享的总上限；
    - 空关键词或 `limit <= 0` 返回空列表；
    - 超过 `max_file_bytes` 或含 NUL 的文件跳过（不算错误）。
    """
    if not keyword or limit <= 0:
        return []
    if max_file_bytes < 0:
        raise ValueError(f"max_file_bytes 不能为负：{max_file_bytes!r}")
    roots, multi = _normalize_roots(root)
    needle = keyword.lower()
    matches: list[Match] = []
    for base in roots:
        label = str(base) if multi else None
        for path, rel in _iter_files(base, include):
            text = _read_bounded(path, max_file_bytes)
            if text is None:
                continue
            for lineno, line in enumerate(_text_lines(text), 1):
                if needle in line.lower():
                    matches.append(Match(file=rel, line=lineno, text=line, root=label))
                    if len(matches) >= limit:
                        return matches
    return matches


# --- 片段读取 -----------------------------------------------------------------


def _read_window(path: Path, line: int, before: int, after: int) -> tuple[list[str], int, int]:
    """流式读目标行窗口：返回（窗口行, 目标行下标, 实际目标行号）。

    逐行只读到窗口结束；之后为检测 NUL 继续读到 EOF，但改用固定大小分块
    （`_NUL_CHUNK`）：内存不随窗口外最长行增长，二进制文件即使开头几行是
    普通文本也会被拒绝。
    请求行超过文件末尾时夹到最后一行重读（递归至多一层，第二次必然命中）；
    读到含 NUL 的内容即视为二进制，抛 `ValueError`；空文件返回空窗口。
    """
    start = max(1, line - before)
    end = line + after
    lines: list[str] = []
    found = False
    last_lineno = 0
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for lineno, raw in enumerate(handle, 1):
            if "\x00" in raw:
                raise ValueError(f"二进制文件（含 NUL 字节）：{path}")
            last_lineno = lineno
            if start <= lineno <= end:
                lines.append(raw.removesuffix("\n"))
                if lineno == line:
                    found = True
            if lineno >= end:
                break
        # 窗口之后：分块扫描剩余内容，只为 NUL 检测（每块读完即弃）。
        while True:
            chunk = handle.read(_NUL_CHUNK)
            if not chunk:
                break
            if "\x00" in chunk:
                raise ValueError(f"二进制文件（含 NUL 字节）：{path}")
    if found:
        return lines, line - start, line
    if last_lineno == 0:
        return [], 0, line
    # 请求行超出 EOF：夹到最后一行，窗口重算一次（此时 line == last_lineno，必然命中）。
    return _read_window(path, last_lineno, before, after)


def _center_snippet(lines: list[str], target: int, max_chars: int) -> tuple[str, bool]:
    """以目标行为中心对称保留上下文：预算不够时上下两侧交替丢弃，而不是截头。

    目标行本身超过预算时只截目标行（保留行首 + 省略号）。
    返回（片段文本, 是否截断）。
    """
    if max_chars <= 0:
        return "", bool(lines)
    target_line = lines[target]
    if len(target_line) > max_chars:
        return target_line[: max_chars - 1] + _ELLIPSIS, True

    lo = hi = target
    total = len(target_line)
    while True:
        extended = False
        for idx in (lo - 1, hi + 1):
            if idx < 0 or idx >= len(lines):
                continue
            extra = len(lines[idx]) + 1  # 行内容 + 一个换行
            if total + extra <= max_chars:
                total += extra
                if idx < lo:
                    lo = idx
                else:
                    hi = idx
                extended = True
        if not extended:
            break
    snippet = "\n".join(lines[lo : hi + 1])
    return snippet, lo > 0 or hi < len(lines) - 1


def read_snippet(
    root: str | Path,
    rel_path: str,
    line: int,
    *,
    before: int = 3,
    after: int = 3,
    max_chars: int = 4096,
) -> Snippet:
    """读 `rel_path` 第 `line` 行（1-based）及前后上下文。

    - `snippet` 是 `[line-before, line+after]` 窗口；超过 `max_chars` 时以目标行
      为中心对称收缩，`truncated=True`；
    - `text` 恒为目标行原文；`line` 超出 EOF 时夹到最后一行；
    - 文件不存在抛 `FileNotFoundError`，含 NUL 的二进制抛 `ValueError`。
    """
    if not isinstance(line, int) or isinstance(line, bool) or line < 1:
        raise ValueError(f"line 必须是 ≥1 的整数：{line!r}")
    if before < 0 or after < 0:
        raise ValueError(f"before / after 不能为负：{before!r} / {after!r}")
    normalized = _normalize_rel(rel_path)
    target = _safe_relative(root, normalized)
    if not target.exists():
        raise FileNotFoundError(f"文件不存在：{normalized!r}（root={Path(root)}）")
    if not target.is_file():
        raise ValueError(f"不是普通文件：{normalized!r}")
    lines, target_idx, effective = _read_window(target, line, before, after)
    if not lines:
        return Snippet(file=normalized, line=line, text="", snippet="", truncated=False)
    snippet, truncated = _center_snippet(lines, target_idx, max_chars)
    return Snippet(
        file=normalized,
        line=effective,
        text=lines[target_idx],
        snippet=snippet,
        truncated=truncated,
    )


# --- 文档索引 -----------------------------------------------------------------


@dataclass(frozen=True)
class _Heading:
    """一个 markdown 标题：所在文件、行号、级别、标题文本与逐级拼接的路径。"""

    file: str
    line: int
    level: int
    title: str
    path: str


@dataclass(frozen=True)
class _DocSection:
    """一个标题及其正文（到下一个同级或更高级标题为止，含子节）。"""

    heading: _Heading
    body: str


def _heading_of(line: str) -> tuple[int, str] | None:
    """解析标题行，返回（级别, 标题文本）；不是标题返回 None。"""
    match = _HEADING_RE.match(line)
    if match is None:
        return None
    return len(match.group(1)), match.group(2).strip()


def _fence_mask(lines: list[str]) -> list[bool]:
    """标记围栏代码块内的行（含围栏分隔行本身）：标题与段落解析共享同一状态。

    开围栏：最多 3 个缩进 + ≥3 个反引号或波浪号（反引号围栏的信息串不能再含
    反引号）；收围栏：同类字符、长度不短于开围栏、其后只有空白。
    """
    mask = [False] * len(lines)
    fence: tuple[str, int] | None = None
    for index, line in enumerate(lines):
        if fence is None:
            match = _FENCE_RE.match(line)
            if match is None:
                continue
            marker, info = match.group(1), match.group(2)
            if marker[0] == "`" and "`" in info:
                continue
            fence = (marker[0], len(marker))
            mask[index] = True
        else:
            mask[index] = True
            char, length = fence
            if re.fullmatch(rf" {{0,3}}{re.escape(char)}{{{length},}}[ \t]*", line):
                fence = None
    return mask


def _parse_doc(rel: str, lines: list[str]) -> list[_DocSection]:
    """把一个 markdown 文件解析成标题段落列表（标题路径形如 `## 3. 会话 > ### 3.2`）。

    围栏代码块内的 `#` 开头的行不是标题（与 `_paragraphs` 共享围栏状态）。
    """
    headings: list[_Heading] = []
    stack: list[_Heading] = []
    fence = _fence_mask(lines)
    for lineno, line in enumerate(lines, 1):
        if fence[lineno - 1]:
            continue
        parsed = _heading_of(line)
        if parsed is None:
            continue
        level, title = parsed
        while stack and stack[-1].level >= level:
            stack.pop()
        marker = f"{'#' * level} {title}"
        path = f"{stack[-1].path} > {marker}" if stack else marker
        heading = _Heading(file=rel, line=lineno, level=level, title=title, path=path)
        stack.append(heading)
        headings.append(heading)

    sections: list[_DocSection] = []
    for index, heading in enumerate(headings):
        end = len(lines)
        for later in headings[index + 1 :]:
            if later.level <= heading.level:
                end = later.line - 1
                break
        body = "\n".join(lines[heading.line : end]).strip("\n")
        sections.append(_DocSection(heading=heading, body=body))
    return sections


def _paragraphs(lines: list[str]) -> Iterator[tuple[int, str]]:
    """把 markdown 切成块：标题行自成一 块，连续非空行组成一个段落；yield（起始行号, 文本）。

    围栏代码块内不识别标题、空行也不切段（与 `_parse_doc` 共享同一围栏状态）。
    """
    fence = _fence_mask(lines)
    block: list[str] = []
    start = 0
    for lineno, line in enumerate(lines, 1):
        in_fence = fence[lineno - 1]
        heading = None if in_fence else (_heading_of(line) if line.strip() else None)
        if (not line.strip() and not in_fence) or heading is not None:
            if block:
                yield start, "\n".join(block).strip()
                block = []
            if heading is not None:
                yield lineno, line.strip()
            continue
        if not block:
            start = lineno
        block.append(line)
    if block:
        yield start, "\n".join(block).strip()


class DocIndex:
    """根下 markdown 文档的标题索引。

    标题路径逐级拼接（含 `#` 标记），如 `## 3. 会话 > ### 3.2 存储`；
    `section()` 按子串（大小写不敏感）取第一个命中标题的正文（含子节），
    `search()` 以段落 / 标题块为单位返回命中。
    `root` 允许单个根或根序列：多根按根顺序索引，`search()` 命中带 `root`，
    `section()` 取根顺序上的第一个命中。目录不存在时结果为空。
    """

    def __init__(self, root: str | Path | Sequence[str | Path]) -> None:
        self._roots, self._multi = _normalize_roots(root)

    def _rooted(self) -> Iterator[tuple[Path, str | None]]:
        """逐个根 yield（根路径, Match.root 标签）：单根时标签为 None。"""
        for base in self._roots:
            yield base, (str(base) if self._multi else None)

    def _sections(self) -> list[_DocSection]:
        """按根顺序、路径顺序解析全部 markdown 文件的标题段落。"""
        sections: list[_DocSection] = []
        for base, _label in self._rooted():
            for path, rel in _iter_files(base, ("*.md",)):
                text = _read_bounded(path, MAX_DOC_BYTES)
                if text is None:
                    continue
                sections.extend(_parse_doc(rel, _text_lines(text)))
        return sections

    def sections(self) -> list[str]:
        """全部标题路径（文档顺序，含重复）。"""
        return [section.heading.path for section in self._sections()]

    def section(self, title: str) -> str | None:
        """按标题子串（大小写不敏感）取第一个命中段落的正文；未命中返回 None。"""
        needle = title.lower()
        for section in self._sections():
            if needle in section.heading.path.lower():
                return section.body
        return None

    def search(self, keyword: str, *, limit: int = 20) -> list[Match]:
        """段落级关键词搜索（大小写不敏感子串）；空关键词或 `limit <= 0` 返回空列表。"""
        if not keyword or limit <= 0:
            return []
        needle = keyword.lower()
        matches: list[Match] = []
        for base, label in self._rooted():
            for path, rel in _iter_files(base, ("*.md",)):
                text = _read_bounded(path, MAX_DOC_BYTES)
                if text is None:
                    continue
                for start, block in _paragraphs(_text_lines(text)):
                    if needle in block.lower():
                        matches.append(Match(file=rel, line=start, text=block, root=label))
                        if len(matches) >= limit:
                            return matches
        return matches
