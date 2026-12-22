"""受控子进程：总截止时间、有界输出、进程树清理（审计 S01 / C05 / G08 / G09，#49）。

`toolkit.process`、`provider_login`、`subscription` 的子进程调用共用本模块：

- **有界输出**：边读边截尾（只保留最后 `max_output` 个字符），不会先无界缓冲再截断；
- **总截止时间**：从启动到回收（含进程树清理）都有上限；
- **进程树清理**：Windows 用 `taskkill /T /F`（直接 kill 只杀 `cmd.exe`），POSIX 用独立
  会话 + `killpg`；清理失败通过返回值暴露，由调用方报告，不静默。

零运行时依赖：只用标准库。
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

#: 缺省命令超时（秒）。
DEFAULT_TIMEOUT_S = 300.0
#: 输出保留的最大字符数（尾部更重要）。
MAX_OUTPUT_CHARS = 20_000
#: 读管道的块大小（字符）。
_READ_CHUNK = 4096
#: 等待读线程收尾的上限（秒）。
_READ_JOIN_S = 2.0
#: 进程树清理 / 管道回收的宽限（秒）。
REAP_GRACE_S = 2.0


@dataclass(frozen=True)
class ProcessResult:
    """一次受控执行的结果。"""

    returncode: int
    output: str
    timed_out: bool = False
    #: 进程树清理是否干净（False = 已尽力，但可能残留进程）。
    cleanup_ok: bool = True
    #: 输出是否超过上限被截尾。
    truncated: bool = False
    #: 单独捕获的 stderr（`merge_stderr=False` 时才有内容）。
    stderr: str = ""


class _TailCollector:
    """线程安全的有界尾部缓冲：内存 ∝ `limit`，不随子进程输出增长。"""

    def __init__(self, limit: int) -> None:
        self._limit = max(0, int(limit))
        self._lock = threading.Lock()
        self._chunks: deque[str] = deque()
        self._size = 0
        self._truncated = False

    def push(self, chunk: str) -> None:
        if not chunk:
            return
        with self._lock:
            self._chunks.append(chunk)
            self._size += len(chunk)
            while self._chunks and self._size - len(self._chunks[0]) >= self._limit:
                self._size -= len(self._chunks.popleft())
                self._truncated = True
            if self._size > self._limit:
                self._truncated = True

    def result(self) -> tuple[str, bool]:
        with self._lock:
            text = "".join(self._chunks)
            kept = text[-self._limit :] if self._limit > 0 else ""
            return kept, self._truncated


def _read_stream(stream: IO[str], collector: _TailCollector) -> None:
    """读完管道并把内容推进有界缓冲（丢弃全文，只留尾部）。

    不关闭流：超时路径上 `_reap_bounded` 的 `communicate` 仍要读同一个管道。
    """
    try:
        while True:
            chunk = stream.read(_READ_CHUNK)
            if not chunk:
                return
            collector.push(chunk)
    except (OSError, ValueError):
        return


def _drain(process: subprocess.Popen[Any]) -> None:
    """daemon 线程里把管道读干净；可能一直阻塞，但不会拖住公共 API。"""
    try:
        process.communicate()
    except Exception:  # noqa: BLE001, S110 - 清理线程只负责收敛，不允许再抛出
        pass


def _reap_bounded(process: subprocess.Popen[Any], *, deadline: float) -> None:
    """按同一个 deadline 有界回收管道：每一段只拿剩余时间（M1）。"""
    remaining = max(0.0, deadline - time.monotonic())
    try:
        process.communicate(timeout=remaining)
        return
    except subprocess.TimeoutExpired:
        pass
    except (OSError, ValueError):
        return
    drain = threading.Thread(target=_drain, args=(process,), daemon=True)
    drain.start()
    drain.join(max(0.0, deadline - time.monotonic()))
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=max(0.0, deadline - time.monotonic()))


def terminate_tree(process: subprocess.Popen[Any], *, grace_s: float | None = None) -> bool:
    """终止整棵进程树并有界回收；返回是否干净（False = 已尽力但可能残留）。

    Windows 上直接 `kill()` 只杀 `cmd.exe`；孙进程仍持有管道时后续回收会永久阻塞，
    所以先 `taskkill /T`。POSIX 上依赖 `start_new_session=True` 建立的独立进程组，
    用 `killpg` 达到同样效果。整个清理（taskkill + 回收）共用一个 grace deadline，
    因此总耗时有上界，不是每段各等一个 grace（M1）。
    """
    grace = REAP_GRACE_S if grace_s is None else grace_s
    deadline = time.monotonic() + max(0.0, grace)
    cleaned = True
    if sys.platform == "win32":
        try:
            outcome = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                capture_output=True,
                timeout=max(0.0, deadline - time.monotonic()),
                check=False,
            )
            # 退出码非 0 也可能只是进程已退出：以最终状态为准，但记下异常信号。
            if outcome.returncode != 0 and process.poll() is None:
                cleaned = False
        except (OSError, subprocess.TimeoutExpired):
            cleaned = False
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            cleaned = False
    with contextlib.suppress(OSError):
        process.kill()
    _reap_bounded(process, deadline=deadline)
    if process.poll() is None:
        cleaned = False
    return cleaned


def _write_stdin(stream: IO[str], text: str) -> None:
    """后台写 stdin 并关闭：子进程不读 stdin 时不会卡住调用方（M1）。

    超时后进程树被终止，写入随之失败（BrokenPipe 等），这里吞掉即可。
    """
    try:
        stream.write(text)
    except (OSError, ValueError):
        pass
    finally:
        with contextlib.suppress(OSError, ValueError):
            stream.close()


def run(
    command: str | Sequence[str],
    *,
    shell: bool = False,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    input_text: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    max_output: int = MAX_OUTPUT_CHARS,
    merge_stderr: bool = True,
) -> ProcessResult:
    """启动并等待一个子进程：有界输出、总截止时间、超时清理进程树。

    - 启动失败（OSError）原样抛出，由调用方折算成自己的错误模型；
    - 超时：清理进程树后返回 `timed_out=True`（`cleanup_ok` 报告是否干净）；
    - **总时间上界** = `timeout` + 清理宽限（`REAP_GRACE_S`）+ 读线程收尾（`_READ_JOIN_S`），
      清理与回收共用同一个 deadline；
    - `input_text` 由后台线程写入 stdin（子进程不读时也不会卡住）；未提供时 stdin
      继承父进程（与旧 `run_cmd` / CLI 兜底一致，M10）；
    - `env` 是**完整环境**（调用方决定是否与 `os.environ` 合并）；
    - 输出是尾部，最多 `max_output` 个字符；`merge_stderr=True` 时 stdout+stderr 合并，
      否则 stderr 单独有界捕获到 `ProcessResult.stderr`。
    """
    process = subprocess.Popen(
        command,
        shell=shell,
        cwd=None if cwd is None else str(cwd),
        env=None if env is None else dict(env),
        # M10：未提供输入时保持旧行为（继承父进程 stdin），只有明确要给输入才建管道。
        stdin=subprocess.PIPE if input_text is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        # POSIX：独立会话，超时可整组 kill（Windows 上该参数无效果）。
        start_new_session=os.name != "nt",
    )
    collector = _TailCollector(max_output)
    assert process.stdout is not None
    reader = threading.Thread(
        target=_read_stream, args=(process.stdout, collector), name="process-reader", daemon=True
    )
    reader.start()
    err_collector = _TailCollector(max_output)
    err_reader: threading.Thread | None = None
    if not merge_stderr and process.stderr is not None:
        err_reader = threading.Thread(
            target=_read_stream,
            args=(process.stderr, err_collector),
            name="process-stderr-reader",
            daemon=True,
        )
        err_reader.start()
    writer: threading.Thread | None = None
    if input_text is not None and process.stdin is not None:
        writer = threading.Thread(
            target=_write_stdin, args=(process.stdin, input_text), name="process-stdin-writer", daemon=True
        )
        writer.start()
    timed_out = False
    cleanup_ok = True
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        cleanup_ok = terminate_tree(process)
    # 读线程的收尾也共用一个 deadline：进程树已终止时管道很快 EOF。
    join_deadline = time.monotonic() + _READ_JOIN_S
    reader.join(max(0.0, join_deadline - time.monotonic()))
    if err_reader is not None:
        err_reader.join(max(0.0, join_deadline - time.monotonic()))
    if writer is not None:
        writer.join(max(0.0, join_deadline - time.monotonic()))
    output, truncated = collector.result()
    stderr, _ = err_collector.result()
    code = process.returncode if process.returncode is not None else -1
    return ProcessResult(
        returncode=code,
        output=output,
        timed_out=timed_out,
        cleanup_ok=cleanup_ok,
        truncated=truncated,
        stderr=stderr,
    )
