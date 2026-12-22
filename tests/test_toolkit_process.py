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

    monkeypatch.setattr(subprocess, "Popen", boom)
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


def test_run_cmd_invalid_command_and_cwd_use_error_model(tmp_path):
    """C05：非法命令 / cwd 走返回码（127 + 说明），不抛裸 ValueError。"""
    for bad in ("a\x00b", ""):
        code, output = run_cmd(bad)
        assert code == 127
        assert "failed to run" in output
    code, output = run_cmd("echo hi", cwd=str(tmp_path / "missing"))
    assert code == 127
    assert "cwd" in output
    code, output = run_cmd("echo hi", cwd="a\x00b")
    assert code == 127
    code, output = run_cmd("echo hi", cwd=123)  # M9：非法类型同样折算 127，不抛 TypeError
    assert code == 127
    assert "cwd" in output


def test_run_cmd_output_is_collected_bounded(monkeypatch):
    """S01/G08：输出边读边截尾（有界收集），不是先无界缓冲。"""
    import loop_graph_core.toolkit.process as process_mod

    monkeypatch.setattr(process_mod, "MAX_OUTPUT", 64)
    code, output = run_cmd(_python("print('A' * 5000 + 'TAIL-MARKER')"))
    assert code == 0
    assert len(output) <= 64
    assert output.rstrip("\r\n").endswith("TAIL-MARKER")  # 保留尾部


def test_run_cmd_timeout_terminates_process_tree(tmp_path):
    """S01：超时后整棵进程树被终止（孙进程不再运行），且总时长有界。"""
    import time

    ticker = tmp_path / "ticker.py"
    ticker.write_text(
        "import pathlib, time\n"
        "while True:\n"
        "    pathlib.Path('tick.txt').write_text(str(time.time()))\n"
        "    time.sleep(0.1)\n",
        encoding="utf-8",
    )
    holder = tmp_path / "holder.py"
    holder.write_text(
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, {str(ticker)!r}])\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    tick_file = tmp_path / "tick.txt"
    started = time.monotonic()
    code, output = run_cmd(f'"{sys.executable}" "{holder}"', cwd=str(tmp_path), timeout=1)
    elapsed = time.monotonic() - started
    assert code == 124
    assert "timeout after 1s" in output
    assert elapsed < 20  # 清理有界，不会等孙进程 30s
    assert tick_file.is_file()
    first = tick_file.read_text(encoding="utf-8")
    time.sleep(0.6)
    assert tick_file.read_text(encoding="utf-8") == first  # 孙进程已被终止
