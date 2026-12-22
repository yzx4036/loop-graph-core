"""toolkit/process：run_cmd 的返回契约（退出码、输出合并、超时、无法启动）。"""

from __future__ import annotations

import subprocess
import sys

from loop_graph_core.toolkit.process import run_cmd


def _python(code: str) -> str:
    return f'"{sys.executable}" -c "{code}"'


def test_run_cmd_returns_exit_code_and_output():
    code, output = run_cmd(_python("print('hello from child')"))
    assert code == 0
    assert "hello from child" in output


def test_run_cmd_merges_stderr_and_nonzero_exit():
    code, output = run_cmd(_python("import sys; sys.stderr.write('bad thing'); sys.exit(3)"))
    assert code == 3
    assert "bad thing" in output


def test_run_cmd_passes_stdin():
    code, output = run_cmd(_python("import sys; print(sys.stdin.read().upper())"), input_text="abc")
    assert code == 0
    assert "ABC" in output


def test_run_cmd_timeout_returns_124():
    code, output = run_cmd(_python("import time; time.sleep(2)"), timeout=1)
    assert code == 124
    assert output.startswith("timeout after 1s")


def test_run_cmd_unlaunchable_returns_127(monkeypatch):
    """启动失败（OSError）按契约折算为 127，不抛未分类异常。"""

    def boom(*args, **kwargs):
        raise OSError("no such program")

    monkeypatch.setattr(subprocess, "run", boom)
    code, output = run_cmd("missing-program")
    assert code == 127
    assert "failed to run" in output


def test_run_cmd_truncates_output_tail(monkeypatch):
    import loop_graph_core.toolkit.process as process_mod

    monkeypatch.setattr(process_mod, "MAX_OUTPUT", 10)
    code, output = run_cmd(_python("print('0123456789ABCDEF')"))
    assert code == 0
    assert len(output) <= 10  # 只保留尾部
    assert output.rstrip("\r\n").endswith("ABCDEF")
