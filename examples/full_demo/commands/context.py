"""context 子命令：演示多知识库检索、片段读取、文档索引与路径安全。"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from loop_graph_core.cli import emit_json, runtime_error
from loop_graph_core.context import DocIndex, PathEscapeError, read_snippet, search_files

from ..common import SubParsers


def _cmd_search(args: argparse.Namespace) -> int:
    """聚合多个知识库根的关键词命中；根列表暂由 CLI 参数模拟配置字段。"""
    matches: list[dict[str, Any]] = []
    for root_index, root in enumerate(args.root):
        matches.extend(
            {"root_index": root_index, **match.to_dict()}
            for match in search_files(root, args.keyword)
        )
    emit_json(
        {
            "keyword": args.keyword,
            "roots": [str(root) for root in args.root],
            "configuration_note": "当前由 --root 模拟多知识库配置；后续接入迭代 15 配置字段。",
            "match_count": len(matches),
            "matches": matches,
        }
    )
    return 0


def _cmd_snippet(args: argparse.Namespace) -> int:
    """按目标行读取片段；框架在截断时以目标行为中心保留上下文。"""
    try:
        snippet = read_snippet(
            args.root,
            args.file,
            args.line,
            before=args.before,
            after=args.after,
            max_chars=args.max_chars,
        )
    except (PathEscapeError, FileNotFoundError, ValueError) as exc:
        return runtime_error(str(exc))
    emit_json(snippet.to_dict())
    return 0


def _cmd_docs(args: argparse.Namespace) -> int:
    """按标题子串从 root 下的 Markdown 文档索引中取段落。"""
    body = DocIndex(args.root).section(args.title)
    if body is None:
        return runtime_error(f"未找到文档标题：{args.title!r}")
    emit_json({"title": args.title, "root": str(args.root), "section": body})
    return 0


def _cmd_escape(args: argparse.Namespace) -> int:
    """尝试 `../` 与绝对路径，返回结构化拒绝读数而不读取越界文件。"""
    absolute = str((Path(args.root).resolve() / "escape-probe.txt").resolve())
    attempts = (("../outside.txt", "parent traversal"), (absolute, "absolute path"))
    results: list[dict[str, str]] = []
    for path, label in attempts:
        try:
            read_snippet(args.root, path, 1)
        except PathEscapeError as exc:
            results.append({"attempt": label, "path": path, "result": "rejected", "reason": str(exc)})
        else:
            return runtime_error(f"路径逃逸防护未拒绝 {label}")
    emit_json({"status": "ok", "rejected": results})
    return 0


def register(subparsers: SubParsers) -> None:
    """注册 context 检索、片段、文档索引与路径逃逸演示命令。"""
    group = subparsers.add_parser(
        "context", help="上下文检索（多知识库根 / 片段 / 文档索引；迭代 15 已实现）"
    )
    sub = group.add_subparsers(dest="context_command", required=True)

    search = sub.add_parser("search", help="跨多个知识库根检索文本行")
    search.add_argument("keyword")
    search.add_argument("--root", type=Path, action="append", required=True, help="知识库根，可重复")
    search.set_defaults(func=_cmd_search)

    snippet = sub.add_parser("snippet", help="按行读取并居中保留的文本片段")
    snippet.add_argument("file")
    snippet.add_argument("line", type=int)
    snippet.add_argument("--root", type=Path, required=True)
    snippet.add_argument("--before", type=int, default=3)
    snippet.add_argument("--after", type=int, default=3)
    snippet.add_argument("--max-chars", type=int, default=4096)
    snippet.set_defaults(func=_cmd_snippet)

    docs = sub.add_parser("docs", help="按标题从 Markdown 文档索引取段落")
    docs.add_argument("title")
    docs.add_argument("--root", type=Path, required=True)
    docs.set_defaults(func=_cmd_docs)

    escape = sub.add_parser("escape", help="结构化演示拒绝父目录与绝对路径")
    escape.add_argument("--root", type=Path, required=True)
    escape.set_defaults(func=_cmd_escape)
