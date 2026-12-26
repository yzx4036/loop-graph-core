"""demo 同步门禁（D16）测试：真实清单通过 + 各类反例必须报错。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "check-demo-sync.py"


def _load_gate():
    """脚本文件名带连字符，不能直接 import：按路径加载模块。"""
    spec = importlib.util.spec_from_file_location("check_demo_sync", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write(root: Path, rel: str, content: str = "") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _fixture(tmp_path: Path) -> tuple[Path, Path]:
    """构造最小可解析仓库：含已映射目录、包 __init__.py、完整命令注册树与测试。"""
    root = tmp_path / "repo"
    _write(root, "src/loop_graph_core/__init__.py")
    _write(root, "src/loop_graph_core/known.py", "VALUE = 1\n")
    _write(root, "src/loop_graph_core/_internal.py", "VALUE = 1\n")
    _write(root, "src/loop_graph_core/plugins/__init__.py")
    _write(
        root,
        "src/loop_graph_core/plugins/__main__.py",
        "from .cli import main\nraise SystemExit(main())\n",
    )
    _write(
        root,
        "src/loop_graph_core/plugins/cli.py",
        "def build_parser():\n"
        "    parser = _Parser()\n"
        "    sub = parser.add_subparsers(dest='command')\n"
        "    sub.add_parser('list', help='list plugins')\n"
        "    return parser\n",
    )
    _write(root, "src/loop_graph_core/graph/__init__.py")
    _write(root, "src/loop_graph_core/graph/existing.py", "VALUE = 1\n")

    _write(
        root,
        "examples/full_demo/__main__.py",
        "from .cli import main\nif __name__ == '__main__':\n    raise SystemExit(main())\n",
    )
    _write(
        root,
        "examples/full_demo/cli.py",
        "COMMANDS = (\n"
        "    plugin,\n"
        "    graphmod,\n"
        ")\n",
    )
    _write(
        root,
        "examples/full_demo/commands/plugin.py",
        "def register(subparsers):\n"
        "    group = subparsers.add_parser('plugin')\n"
        "    sub = group.add_subparsers(dest='plugin_command')\n"
        "    demo = sub.add_parser('demo')\n"
        "    demo.add_argument('--root', default=None)\n"
        "    demo.set_defaults(func=_cmd_demo)\n",
    )
    _write(
        root,
        "examples/full_demo/commands/graphmod.py",
        "def register(subparsers):\n"
        "    group = subparsers.add_parser('graph')\n"
        "    sub = group.add_subparsers(dest='graph_command')\n"
        "    run_p = sub.add_parser('run')\n"
        "    run_p.set_defaults(func=_cmd_run)\n",
    )
    _write(
        root,
        "scripts/check-compat.py",
        "import argparse\n"
        "parser = argparse.ArgumentParser()\n"
        "parser.add_argument('--baseline', default=None)\n",
    )
    _write(
        root,
        "tests/test_x.py",
        "def test_known():\n    assert True\n\n\ndef test_other():\n    assert True\n",
    )
    manifest: dict[str, Any] = {
        "schema": 1,
        "areas": [
            {
                "area": "core",
                "modules": [
                    "src/loop_graph_core/__init__.py",
                    "src/loop_graph_core/known.py",
                ],
                "demo": "python -m full_demo plugin demo",
                "test": "tests/test_x.py",
                "test_selector": "tests/test_x.py::test_known",
                "demo_files": ["examples/full_demo/commands/plugin.py"],
            },
            {
                "area": "plugins-cli",
                "modules": [
                    "src/loop_graph_core/plugins/__init__.py",
                    "src/loop_graph_core/plugins/cli.py",
                ],
                "demo": "python -m loop_graph_core.plugins list",
                "test": "tests/test_x.py",
                "test_selector": "tests/test_x.py::test_known",
            },
            {
                "area": "graph",
                "modules": [
                    "src/loop_graph_core/graph/__init__.py",
                    "src/loop_graph_core/graph/existing.py",
                ],
                "demo": "python -m full_demo graph run",
                "test": "tests/test_x.py",
                "test_selector": "tests/test_x.py::test_other",
            },
            {
                "area": "gate-script",
                "modules": ["scripts/check-compat.py"],
                "demo": "python scripts/check-compat.py --baseline docs/base.json",
                "test": "tests/test_x.py",
                "test_selector": "tests/test_x.py::test_other",
            },
        ],
    }
    manifest_path = root / "examples" / "full_demo" / "DEMO_COVERAGE.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return root, manifest_path


def test_demo_coverage_manifest_passes(capsys):
    """仓库真实 DEMO_COVERAGE.json 通过门禁，并输出 PASS 摘要；__init__.py 计入盘点。"""
    module = _load_gate()
    discovered = module.public_modules()
    assert "src/loop_graph_core/__init__.py" in discovered
    assert "src/loop_graph_core/plugins/__init__.py" in discovered
    assert all("__pycache__" not in item for item in discovered)
    assert module.check_manifest() == []
    assert module.main([]) == 0
    out = capsys.readouterr().out
    assert out.startswith("PASS:")
    assert "public modules" in out


def test_uncovered_public_module_fails_gate(tmp_path):
    """反例：在已映射目录内新增公开模块、以及删除清单里的 __init__.py 都必须报错。"""
    module = _load_gate()
    root, manifest_path = _fixture(tmp_path)
    # 基线：所有公开模块（含各包 __init__.py）精确登记后通过。
    assert module.check_manifest(manifest_path, root=root) == []

    # 在已映射目录（plugins/、graph/）内新增公开模块：不得被任何目录映射自动吸收。
    _write(root, "src/loop_graph_core/plugins/uncovered_mod.py", "VALUE = 1\n")
    _write(root, "src/loop_graph_core/graph/new_mod.py", "VALUE = 1\n")
    problems = module.check_manifest(manifest_path, root=root)
    joined = "\n".join(problems)
    assert "src/loop_graph_core/plugins/uncovered_mod.py" in joined
    assert "src/loop_graph_core/graph/new_mod.py" in joined
    assert module.main(["--root", str(root)]) == 1

    # __init__.py 参与盘点：从清单去掉 graph/__init__.py 必须报缺失。
    _write(root, "src/loop_graph_core/plugins/uncovered_mod.py", "VALUE = 1\n")
    (root / "src/loop_graph_core/graph/new_mod.py").unlink()
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    graph_area = next(a for a in data["areas"] if a["area"] == "graph")
    graph_area["modules"] = ["src/loop_graph_core/graph/existing.py"]
    manifest_path.write_text(json.dumps(data), encoding="utf-8")
    problems = module.check_manifest(manifest_path, root=root)
    assert any("src/loop_graph_core/graph/__init__.py" in item for item in problems)


def test_full_command_path_validation_rejects_nonexistent_path(tmp_path):
    """token 都存在但完整 argparse 路径不存在、插件 CLI 非法子命令、脚本未知开关都必须被拒。"""
    module = _load_gate()
    root, manifest_path = _fixture(tmp_path)
    base = json.loads(manifest_path.read_text(encoding="utf-8"))

    # `plugin` 与 `run` 各自都是合法 token，但 `plugin run` 不是合法路径。
    cases = [
        ("python -m full_demo plugin run", "未注册的完整命令路径"),
        ("python -m full_demo run plugin", "未注册的完整命令路径"),
        ("python -m loop_graph_core.plugins list extra", "未注册的完整命令路径"),
        ("python -m loop_graph_core.plugins bogus", "未注册的完整命令路径"),
        ("python scripts/check-compat.py --bogus", "未声明的选项"),
    ]
    for demo, expected in cases:
        data = json.loads(json.dumps(base))
        data["areas"][0]["demo"] = demo
        manifest_path.write_text(json.dumps(data), encoding="utf-8")
        problems = module.check_manifest(manifest_path, root=root)
        assert any(expected in item for item in problems), (demo, problems)

    # 合法路径（含 --help）仍应通过。
    for demo in (
        "python -m full_demo plugin demo",
        "python -m full_demo plugin --help",
        "python -m loop_graph_core.plugins list",
        "python scripts/check-compat.py --baseline docs/base.json",
    ):
        data = json.loads(json.dumps(base))
        data["areas"][0]["demo"] = demo
        manifest_path.write_text(json.dumps(data), encoding="utf-8")
        assert module.check_manifest(manifest_path, root=root) == [], demo


def test_missing_test_selector_or_directory_prefix_fails_gate(tmp_path):
    """反例：测试文件/选择器/函数缺失、目录前缀写法、demo_files 缺失都应报错。"""
    module = _load_gate()
    root, manifest_path = _fixture(tmp_path)
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["areas"][0]["test"] = "tests/missing_test.py"
    data["areas"][0]["test_selector"] = "tests/missing_test.py::test_x"
    data["areas"][0]["demo_files"] = ["examples/full_demo/missing.py"]
    data["areas"][1]["modules"] = ["src/loop_graph_core/plugins/"]
    data["areas"][2]["test_selector"] = "tests/test_x.py::test_does_not_exist"
    data["areas"][3]["test_selector"] = "tests/test_x.py::helper_not_test"
    manifest_path.write_text(json.dumps(data), encoding="utf-8")
    problems = module.check_manifest(manifest_path, root=root)
    joined = "\n".join(problems)
    assert "test 文件不存在：tests/missing_test.py" in joined
    assert "demo_files 路径不存在：examples/full_demo/missing.py" in joined
    assert "禁止目录前缀" in joined
    assert "test_selector 指向的测试函数不存在" in joined
    assert "必须指向 def test_" in joined

def test_main_dispatch_and_option_values_and_module_level_selector(tmp_path):
    """反例：空 __main__.py、未知 CLI 开关、缺值选项、类内 test_ 均须失败关闭。"""
    module = _load_gate()
    root, manifest_path = _fixture(tmp_path)
    base = json.loads(manifest_path.read_text(encoding="utf-8"))

    # 空 __main__.py：路径虽登记但入口不分派，必须失败。
    _write(root, "examples/full_demo/__main__.py")
    problems = module.check_manifest(manifest_path, root=root)
    assert any("未分派到 cli.main()" in item for item in problems)
    _write(root, "examples/full_demo/__main__.py", "from .cli import main\nif __name__ == '__main__':\n    raise SystemExit(main())\n")

    cases = [
        ("python -m full_demo plugin demo --bogus", "未声明的选项"),
        ("python -m loop_graph_core.plugins list --bogus", "未声明的选项"),
        ("python scripts/check-compat.py --baseline", "缺少必需值"),
    ]
    for demo, expected in cases:
        data = json.loads(json.dumps(base))
        data["areas"][0]["demo"] = demo
        manifest_path.write_text(json.dumps(data), encoding="utf-8")
        problems = module.check_manifest(manifest_path, root=root)
        assert any(expected in item for item in problems), (demo, problems)

    # 类内 test_ 方法不是 pytest 模块级选择器。
    _write(root, "tests/test_x.py", "class Holder:\n    def test_nested(self):\n        pass\n")
    data = json.loads(json.dumps(base))
    data["areas"][0]["test_selector"] = "tests/test_x.py::test_nested"
    manifest_path.write_text(json.dumps(data), encoding="utf-8")
    problems = module.check_manifest(manifest_path, root=root)
    assert any("test_selector 指向的测试函数不存在" in item for item in problems)

def test_entry_hidden_main_per_command_options_and_fixture_selector(tmp_path):
    """反例：main 藏在未调用函数、跨命令误用开关、@pytest.fixture 修饰的 test_ 均须失败。"""
    module = _load_gate()
    root, manifest_path = _fixture(tmp_path)
    base = json.loads(manifest_path.read_text(encoding="utf-8"))

    # main() 藏在未调用的函数里：入口不分派。
    _write(root, "examples/full_demo/__main__.py", "from .cli import main\ndef unused():\n    main()\n")
    assert any("未分派到 cli.main()" in item for item in module.check_manifest(manifest_path, root=root))
    _write(root, "examples/full_demo/__main__.py", "from .cli import main\nif __name__ == '__main__':\n    raise SystemExit(main())\n")

    # --root 属于 plugin demo，不属于 graph run，不得按全局汇总放行。
    data = json.loads(json.dumps(base))
    data["areas"][0]["demo"] = "python -m full_demo graph run --root /tmp/x"
    manifest_path.write_text(json.dumps(data), encoding="utf-8")
    assert any("未声明的选项" in item for item in module.check_manifest(manifest_path, root=root))

    # 合法：plugin demo 使用自己的 --root。
    data["areas"][0]["demo"] = "python -m full_demo plugin demo --root /tmp/x"
    manifest_path.write_text(json.dumps(data), encoding="utf-8")
    assert module.check_manifest(manifest_path, root=root) == []

    # @pytest.fixture 修饰的模块级 test_* 不可收集。
    _write(
        root,
        "tests/test_x.py",
        "import pytest\n@pytest.fixture\ndef test_fake():\n    return 1\n\ndef test_known():\n    pass\n",
    )
    data["areas"][0]["test_selector"] = "tests/test_x.py::test_fake"
    manifest_path.write_text(json.dumps(data), encoding="utf-8")
    assert any("test_selector 指向的测试函数不存在" in item for item in module.check_manifest(manifest_path, root=root))
