"""仓库读写助手：路径约束、有界读取、grep 与一次性沙箱副本。

提取自 bugfix-loop `tools.py`（`safe_repo_path` / `read_text` / `grep_repo` /
`extract_keywords` / `repo_sandbox`），去掉对具体业务目录名的硬编码。
"""

from __future__ import annotations

import re
import shutil
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

#: 单次读取上限（字节）。
MAX_READ_BYTES = 64_000
#: grep 单文件上限（字节）。
MAX_GREP_BYTES = 1_000_000
#: grep 缺省跳过的目录名（低于仓库根、按相对路径组件匹配）。
SKIP_DIRS = frozenset(
    {".git", ".venv", "node_modules", "__pycache__", "Library", "Temp", "obj", "bin"}
)
#: grep 跳过的二进制扩展名。
_BINARY_SUFFIXES = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".fbx", ".wav", ".mp3", ".zip"}
)


def safe_repo_path(root: str | Path, rel: str) -> Path:
    """把 `rel` 解析到 `root` 内；逃出根目录（含符号链接解析后）即 `ValueError`。"""
    base = Path(root).resolve()
    target = (base / rel).resolve()
    if base != target and base not in target.parents:
        raise ValueError(f"path escapes repository root: {rel}")
    return target


def read_text(path: str | Path, limit: int = MAX_READ_BYTES) -> str:
    """有界读取文本：先按字节截断再解码（绝不整文件读入），非法字节替换。"""
    p = Path(path)
    if not p.is_file():
        return ""
    with p.open("rb") as handle:
        data = handle.read(limit)
    return data.decode("utf-8", errors="replace")


def grep_repo(
    root: str | Path,
    pattern: str,
    limit: int = 40,
    *,
    skip_dirs: Iterable[str] = SKIP_DIRS,
) -> list[dict]:
    """在 `root` 下做大小写不敏感的正则搜索，返回 `{file, line, text}` 列表。"""
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error:
        rx = re.compile(re.escape(pattern), re.IGNORECASE)
    hits: list[dict] = []
    base = Path(root)
    base_resolved = base.resolve()
    skipped = set(skip_dirs)
    for path in base.rglob("*"):
        if len(hits) >= limit:
            break
        if not path.is_file():
            continue
        # 只跳过仓库根之下的目录：SKIP_DIRS 不得误伤仓库自身的祖先路径。
        if any(part in skipped for part in path.relative_to(base).parts):
            continue
        # 拒绝指向仓库外的符号链接。
        resolved = path.resolve()
        if base_resolved != resolved and base_resolved not in resolved.parents:
            continue
        if path.suffix.lower() in _BINARY_SUFFIXES:
            continue
        try:
            if path.stat().st_size > MAX_GREP_BYTES:
                continue
            text = read_text(path, limit=MAX_GREP_BYTES)
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                hits.append(
                    {"file": str(path.relative_to(base)), "line": lineno, "text": line.strip()[:200]}
                )
                if len(hits) >= limit:
                    break
    return hits


def extract_keywords(text: str, limit: int = 6) -> list[str]:
    """从缺陷描述里抽标识符风格的词用于 grep（去停用词、去重、保序）。"""
    tokens = re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", text or "")
    stop = {"the", "and", "for", "with", "that", "this", "from", "when", "error", "exception"}
    seen: list[str] = []
    for token in tokens:
        low = token.lower()
        if low in stop or low in seen:
            continue
        seen.append(low)
        if len(seen) >= limit:
            break
    return seen


@contextmanager
def repo_sandbox(
    repo: str | Path,
    *,
    ignore: Iterable[str] = (),
) -> Iterator[Path]:
    """yield 仓库的一次性副本，退出时总是清理。

    `.git` 不复制（副本不是 git 工作树）；`ignore` 额外排除下游状态目录
    （如 `.bugfix-loop`）与字节码缓存。符号链接按链接复制，调用方需自行
    拒绝指向副本外的链接。
    """
    source = Path(repo).expanduser().resolve()
    if not source.is_dir():
        raise ValueError(f"repository is not a directory: {source}")
    patterns = (".git", "__pycache__", "*.pyc", *ignore)
    sandbox = Path(tempfile.mkdtemp(prefix="loop-sandbox-"))
    try:
        shutil.copytree(
            source,
            sandbox,
            symlinks=True,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(*patterns),
        )
        yield sandbox
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)
