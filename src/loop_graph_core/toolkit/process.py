"""外部命令执行：受控子进程（总截止时间、有界输出、进程树清理），永不抛未分类异常。

提取自 bugfix-loop `tools.run_cmd`：`input_text` 用于把补丁喂给 ``patch`` / ``git apply``
的 stdin；输出截尾避免把整段构建日志塞进 state。真正的执行器在
`loop_graph_core._process`（与 provider_login / subscription 共用，S01）。
"""

from __future__ import annotations

import os
from pathlib import Path

from .._process import run

#: 缺省命令超时（秒）。
DEFAULT_TIMEOUT = 300
#: 返回输出保留的最大字符数（尾部更重要）。
MAX_OUTPUT = 20_000


def _invalid(cmd: str, cwd: str | None) -> str | None:
    """显式校验命令与 cwd：非法输入走返回码，不抛未分类异常（C05 / M9）。"""
    if not isinstance(cmd, str) or not cmd:
        return "命令必须是非空字符串"
    if "\x00" in cmd:
        return "命令含 NUL 字符"
    if cwd is not None:
        try:
            cwd_text = os.fspath(cwd)
        except TypeError:
            return f"cwd 类型不受支持：{type(cwd).__name__}（需要 str 或 Path）"
        if not isinstance(cwd_text, str):
            return f"cwd 类型不受支持：{type(cwd).__name__}（需要 str 或 Path）"
        if "\x00" in cwd_text:
            return "cwd 含 NUL 字符"
        if not Path(cwd_text).is_dir():
            return f"cwd 不是目录：{cwd_text!r}"
    return None


def run_cmd(
    cmd: str,
    cwd: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    input_text: str | None = None,
) -> tuple[int, str]:
    """执行 shell 命令，返回 `(退出码, stdout+stderr 的尾部)`。

    - 非法命令 / cwd（NUL 字符、cwd 不是目录）→ `(127, 说明)`，不抛未分类异常；
    - 超时 → `(124, 说明)`（与 GNU timeout 的退出码一致）；进程树清理失败会写进说明；
    - 无法启动 → `(127, 说明)`；
    - 输出边读边截尾到 `MAX_OUTPUT` 字符（不先无界缓冲）。

    超时的子进程树会被终止（Windows `taskkill /T`，POSIX 独立会话 + `killpg`）。
    """
    problem = _invalid(cmd, cwd)
    if problem is not None:
        return 127, f"failed to run {cmd!r}: {problem}"
    try:
        result = run(
            cmd,
            shell=True,
            cwd=cwd,
            input_text=input_text,
            timeout=float(timeout),
            max_output=MAX_OUTPUT,
        )
    except OSError as exc:
        return 127, f"failed to run {cmd!r}: {exc}"
    if result.timed_out:
        note = "" if result.cleanup_ok else "（进程树清理失败）"
        return 124, f"timeout after {timeout}s: {cmd}{note}"
    return result.returncode, result.output
