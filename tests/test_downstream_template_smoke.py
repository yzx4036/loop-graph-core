"""Smoke: docs/handbook/downstream-template 可独立作为下游起点运行（#3 收口）。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TEMPLATE = REPO / "docs" / "handbook" / "downstream-template"


def test_template_files_exist():
    for rel in [
        "README.md",
        "pyproject.toml",
        "src/my_product/__init__.py",
        "src/my_product/graph.py",
        "src/my_product/cli.py",
        "tests/test_smoke.py",
    ]:
        assert (TEMPLATE / rel).is_file(), rel


def test_template_graph_runs():
    # 直接加载模板源码，避免要求安装模板包；验证模板逻辑可运行。
    src = TEMPLATE / "src"
    sys.path.insert(0, str(src))
    try:
        from my_product.graph import build_graph  # type: ignore

        result = build_graph().invoke({"topic": "demo"})
    finally:
        sys.path = [p for p in sys.path if p != str(src)]
        sys.modules.pop("my_product", None)
        sys.modules.pop("my_product.graph", None)
        sys.modules.pop("my_product.cli", None)
    assert result["status"] == "done"
    assert result["outline"][0] == "demo - 背景"


def test_template_cli_runs():
    env = dict(__import__("os").environ)
    src = str(TEMPLATE / "src")
    env["PYTHONPATH"] = src + (__import__("os").pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(
        [sys.executable, "-m", "my_product.cli", "run", "--topic", "hello"],
        check=False,
        cwd=TEMPLATE,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["topic"] == "hello"
    assert payload["status"] == "done"
