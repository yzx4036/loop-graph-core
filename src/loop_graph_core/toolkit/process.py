"""外部命令执行：捕获输出、超时与退出码，永不抛未分类异常。

提取自 bugfix-loop `tools.run_cmd`：`input_text` 用于把补丁喂给
``patch`` / ``git apply`` 的 stdin；输出截尾避免把整段构建日志塞进 state。
"""

from __future__ import annotations

import subprocess

#: 缺省命令超时（秒）。
DEFAULT_TIMEOUT = 300
#: 返回输出保留的最大字符数（尾部更重要）。
MAX_OUTPUT = 20_000


def run_cmd(
    cmd: str,
    cwd: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    input_text: str | None = None,
) -> tuple[int, str]:
    """执行 shell 命令，返回 `(退出码, stdout+stderr)`。

    - 超时：返回 `(124, 说明)`（与 GNU timeout 的退出码一致）；
    - 无法启动：返回 `(127, 说明)`；
    - 输出按尾部截断到 `MAX_OUTPUT` 字符。
    """
    try:
        proc = subprocess.run(
            cmd,
            shell=True,
            check=False,
            cwd=cwd,
            capture_output=True,
            input=input_text,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )
        output = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode, output[-MAX_OUTPUT:]
    except subprocess.TimeoutExpired:
        return 124, f"timeout after {timeout}s: {cmd}"
    except OSError as exc:
        return 127, f"failed to run {cmd!r}: {exc}"
