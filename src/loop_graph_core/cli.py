"""CLI 工具箱：stdout 单 JSON、运行错误退出码、thread_id 的 argparse 类型。

提取自 game-design-workbench `cli.py` 与 bugfix-loop `cli.py` 的通用件；
命令组装与业务参数留在下游仓，不进本包。

契约（下游 CLI 直接沿用）：

- 成功：stdout 恰好一个 JSON（两空格缩进、中文不转义、**UTF-8 编码**）；
- 运行错误：stdout 为空、原因写 stderr、退出码 1；
- 用法错误：同样退出码 1（`Parser`），全 CLI 只有 0/1 两种退出码。

Windows 控制台缺省不是 UTF-8（CI 上是 cp1252）：写中文前先把流切到 UTF-8，
否则 `sys.stdout.write` 会抛 `UnicodeEncodeError`（本地 macOS/Linux 无此问题）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, NoReturn, TextIO

from .store import ThreadIdError, validate_thread_id

#: 运行错误退出码（stdout 保持为空，原因写 stderr）。
EXIT_RUNTIME_ERROR = 1


class Parser(argparse.ArgumentParser):
    """argparse 用法错误统一退出码 1（不是 argparse 缺省的 2）。"""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        raise SystemExit(EXIT_RUNTIME_ERROR)


def utf8_stream(stream: TextIO) -> TextIO:
    """尽力把文本流切到 UTF-8；不支持 reconfigure 的流原样返回。"""
    reconfigure = getattr(stream, "reconfigure", None)
    if reconfigure is not None:
        try:
            reconfigure(encoding="utf-8")
        except (ValueError, OSError):
            pass
    return stream


def emit_json(obj: Any, out: str | Path | None = None) -> None:
    """把结果写成单个 JSON 到 stdout（中文不转义、两空格缩进、UTF-8）。

    `out` 给定时先写文件再打印：文件写失败不得留下「看起来成功」的 stdout。
    """
    text = json.dumps(obj, indent=2, ensure_ascii=False)
    if out is not None:
        Path(out).write_text(text + "\n", encoding="utf-8")
    utf8_stream(sys.stdout).write(text + "\n")


def runtime_error(message: str) -> int:
    """运行错误：原因写 stderr，返回退出码 1（stdout 保持为空）。"""
    print(message, file=utf8_stream(sys.stderr))
    return EXIT_RUNTIME_ERROR


def thread_id_arg(value: str) -> str:
    """argparse 类型：显式 thread_id 必须安全（非法即参数错）。"""
    try:
        return validate_thread_id(value)
    except ThreadIdError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
