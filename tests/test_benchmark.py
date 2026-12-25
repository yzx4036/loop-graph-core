"""benchmarks/bench.py 的宏基准失败 / 超时分支与退出码测试（#54，故障注入）。"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "benchmarks" / "bench.py"


def _load_bench() -> ModuleType:
    spec = importlib.util.spec_from_file_location("bench_script", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fake_subprocess(run: Any) -> SimpleNamespace:
    return SimpleNamespace(
        run=run,
        TimeoutExpired=subprocess.TimeoutExpired,
        SubprocessError=subprocess.SubprocessError,
    )


def test_macro_timeout_reports_diagnostics_and_fails_main(monkeypatch, capsys):
    module = _load_bench()
    timeouts: list[float | None] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        timeouts.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(
            cmd,
            kwargs.get("timeout") or 0,
            output=b"partial stdout",
            stderr=b"partial stderr",
        )

    monkeypatch.setattr(module, "subprocess", _fake_subprocess(fake_run))
    monkeypatch.setattr(module, "_git_commit", lambda: "abc1234")

    result = module.bench_full_demo_macro(timeout=7.5)
    assert timeouts == [7.5]
    assert result["command"] == "python -m full_demo --help"
    assert result["returncode"] is None
    assert result["available"] is False
    assert result["timed_out"] is True
    assert result["timeout_s"] == 7.5
    assert result["stdout"] == "partial stdout"
    assert result["stderr"] == "partial stderr"
    assert result["elapsed_ms"] >= 0

    code = module.main(["--rounds", "1", "--engine", "minigraph", "--macro-timeout", "7.5"])
    assert code == 1
    captured = capsys.readouterr()
    output = json.loads(captured.out)
    macro = output["macro"]["full_demo_help"]
    assert output["macro_ok"] is False
    assert macro["timed_out"] is True
    assert macro["returncode"] is None
    assert macro["available"] is False
    assert macro["stdout"] == "partial stdout"
    assert macro["stderr"] == "partial stderr"
    assert "macro benchmark failed" in captured.err


def test_macro_nonzero_reports_diagnostics_and_ignore_flag(monkeypatch, capsys):
    module = _load_bench()
    commands: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 3, "macro stdout line", "macro stderr line")

    monkeypatch.setattr(module, "subprocess", _fake_subprocess(fake_run))
    monkeypatch.setattr(module, "_git_commit", lambda: "abc1234")

    code = module.main(["--rounds", "1", "--engine", "minigraph"])
    assert code == 1
    captured = capsys.readouterr()
    output = json.loads(captured.out)
    macro = output["macro"]["full_demo_help"]
    assert output["macro_ok"] is False
    assert macro["returncode"] == 3
    assert macro["timed_out"] is False
    assert macro["available"] is False
    assert macro["stdout"] == "macro stdout line"
    assert macro["stderr"] == "macro stderr line"
    assert "macro benchmark failed" in captured.err

    code = module.main(["--rounds", "1", "--engine", "minigraph", "--ignore-macro-failure"])
    assert code == 0
    captured = capsys.readouterr()
    output = json.loads(captured.out)
    assert output["macro_ok"] is False
    assert output["macro"]["full_demo_help"]["returncode"] == 3
    assert "macro benchmark failed" not in captured.err
    assert commands and all(cmd[-2:] == ["full_demo", "--help"] for cmd in commands)
