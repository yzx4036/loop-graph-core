"""demo 同步门禁（D16）：新增/修改框架功能必须同步更新 demo 与测试。

适用范围：**仅约束本框架仓 `loop-graph-core` 内对框架源码/示例的改动**；
下游业务仓或独立新工程按需自行决定，不受本门禁约束（CI/release 也只在本仓执行）。

读取 `examples/full_demo/DEMO_COVERAGE.json`（`schema: 1`），纯静态校验：

- `areas[].modules` 是**精确文件路径列表**（相对仓库根，禁止目录前缀）：
  `src/loop_graph_core` 下发现的公开 `.py` 集合（含各包 `__init__.py`，排除
  `__pycache__` 与 `_` 前缀内部模块）必须与清单登记的 `src` 模块集合完全相等；
  缺失（新增模块未登记）或多余（文件已删）均 FAIL；
- 每条 `test` 文件存在，`test_selector`（`<test 文件>::<def test_...>`）指向的测试
  函数在 AST 中确实存在；
- 每条 `demo` 命令目标存在且可解析：
  - `python -m full_demo <path...>`：验证 `__main__.py` 分派到 `cli.main()`，静态解析
    `examples/full_demo/cli.py` 的 `COMMANDS` 与各 `commands/<name>.py` 的
    `register()`，核对**完整命令路径**与选项开关/必需值（条件分支失败关闭）；
  - `python -m loop_graph_core.plugins <cmd...>`：同样验证入口分派，并解析
    `src/loop_graph_core/plugins/cli.py` 的 `build_parser()` 子命令与选项；
  - `python scripts/<name>.py [flags]`：脚本文件存在，`--xxx` 开关与必需值在
    `add_argument` 中可解析；
- 可选的 `demo_files` 路径存在；清单登记的每个模块/示例/脚本文件存在。

门禁边界：能自动拦截「新增公开模块未登记」与「映射/命令/测试选择器失效」；
**修改已有公开能力时的 demo/测试同步由 main 验收 + Codex 对抗 + 总剧本覆盖元测试共同保证**，
静态清单不宣称能自动检测语义 diff。

不 import 框架、不执行 demo。问题清单非空即退出码 1。
"""

from __future__ import annotations

import argparse
import ast
import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_PACKAGE = Path("src") / "loop_graph_core"
FULL_DEMO_DIR = Path("examples") / "full_demo"
FULL_DEMO_COMMANDS = FULL_DEMO_DIR / "commands"
PLUGINS_CLI = SRC_PACKAGE / "plugins" / "cli.py"


# --- 公开模块盘点（精确文件路径） --------------------------------------------


def public_modules(root: Path = REPO_ROOT) -> list[str]:
    """枚举 `src/loop_graph_core` 下全部公开 `.py`（含包 `__init__.py`）。"""
    package_root = root / SRC_PACKAGE
    if not package_root.is_dir():
        return []
    modules: list[str] = []
    for path in sorted(package_root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        name = path.name
        if name != "__init__.py" and name.startswith("_"):
            continue
        modules.append(path.relative_to(root).as_posix())
    return modules


def compare_modules(
    discovered: Iterable[str], listed: Iterable[str]
) -> tuple[list[str], list[str]]:
    """精确集合比较：返回（缺失的公开模块，多余/非法的登记项）。"""
    found = set(discovered)
    declared = set(listed)
    missing = sorted(found - declared)
    extra = sorted(declared - found)
    return missing, extra


# --- 静态假设注册树解析（不 import 框架） ------------------------------------


class _Return:
    """符号解释器的返回值包装。"""

    def __init__(self, value: Any) -> None:
        self.value = value


class _ArgparseInterp:
    """极小符号解释器：只跟踪 `add_parser` / `add_subparsers` 构造的命令路径。

    支持字面量 `add_parser("x")`、变量链（`group -> sub -> leaf`）、
    局部 helper 函数（如插件 CLI 的 `add(name, ...)`）与循环注册
    （如 `llm` 的 `for name, ..., handler in ((...), ...)`）。
    """

    def __init__(self) -> None:
        self.paths: set[tuple[str, ...]] = set()
        self.options_by_path: dict[tuple[str, ...], dict[str, bool]] = {}
        self.unbound_options = False
        self.ambiguous = False
        self.functions: dict[
            str, tuple[ast.FunctionDef, dict[str, tuple[str, ...]], dict[str, str]]
        ] = {}

    def walk(
        self,
        stmts: Sequence[ast.stmt],
        paths: dict[str, tuple[str, ...]],
        consts: dict[str, str],
    ) -> _Return | None:
        for stmt in stmts:
            value = self.stmt(stmt, paths, consts)
            if isinstance(value, _Return):
                return value
        return None

    def stmt(
        self,
        node: ast.stmt,
        paths: dict[str, tuple[str, ...]],
        consts: dict[str, str],
    ) -> _Return | None:
        if isinstance(node, ast.FunctionDef):
            self.functions[node.name] = (node, dict(paths), dict(consts))
            return None
        if isinstance(node, ast.Assign):
            value = self.expr(node.value, paths, consts)
            for target in node.targets:
                self.bind(target, value, paths, consts)
            return None
        if isinstance(node, ast.Expr):
            self.expr(node.value, paths, consts)
            return None
        if isinstance(node, ast.Return):
            value = self.expr(node.value, paths, consts) if node.value is not None else None
            return _Return(value)
        if isinstance(node, ast.For):
            items = self.literal(node.iter, consts)
            if isinstance(items, (list, tuple)):
                for item in items:
                    if isinstance(node.target, (ast.Tuple, ast.List)):
                        values = item if isinstance(item, (list, tuple)) else ()
                        for sub_target, sub_value in zip(node.target.elts, values):
                            if isinstance(sub_target, ast.Name):
                                if isinstance(sub_value, str):
                                    consts[sub_target.id] = sub_value
                                else:
                                    paths.pop(sub_target.id, None)
                    elif isinstance(node.target, ast.Name) and isinstance(item, str):
                        consts[node.target.id] = item
                    returned = self.walk(node.body, paths, consts)
                    if isinstance(returned, _Return):
                        return returned
            return None
        if isinstance(node, ast.If):
            # 静态无法确定条件时失败关闭：不把两个分支的命令都算作已注册。
            self.ambiguous = True
            return None
        return None

    def bind(
        self,
        target: ast.expr,
        value: Any,
        paths: dict[str, tuple[str, ...]],
        consts: dict[str, str],
    ) -> None:
        if not isinstance(target, ast.Name):
            return
        if isinstance(value, tuple):
            paths[target.id] = value
            consts.pop(target.id, None)
        elif isinstance(value, str):
            consts[target.id] = value
            paths.pop(target.id, None)

    def literal(self, node: ast.expr, consts: Mapping[str, str]) -> Any:
        """求值不含方法调用的字面量（字符串 / 元组 / 列表）。"""
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return consts.get(node.id)
        if isinstance(node, (ast.Tuple, ast.List)):
            return [self.literal(elt, consts) for elt in node.elts]
        return None

    def receiver_path(
        self, node: ast.expr, paths: Mapping[str, tuple[str, ...]], consts: Mapping[str, str]
    ) -> tuple[str, ...] | None:
        if isinstance(node, ast.Name):
            return paths.get(node.id)
        value = self.expr(node, dict(paths), dict(consts))
        return value if isinstance(value, tuple) else None

    def expr(
        self,
        node: ast.expr,
        paths: dict[str, tuple[str, ...]],
        consts: dict[str, str],
    ) -> Any:
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute):
                if func.attr == "add_parser":
                    base = self.receiver_path(func.value, paths, consts)
                    if base is None or not node.args:
                        return None
                    name = self.literal(node.args[0], consts)
                    if not isinstance(name, str):
                        return None
                    path = (*base, name)
                    self.paths.add(path)
                    return path
                if func.attr == "add_subparsers":
                    return self.receiver_path(func.value, paths, consts)
                if func.attr == "add_argument":
                    base = self.receiver_path(func.value, paths, consts)
                    if base is None:
                        self.unbound_options = True
                        return None
                    keywords = {kw.arg: kw.value for kw in node.keywords}
                    action = (
                        keywords["action"].value
                        if isinstance(keywords.get("action"), ast.Constant)
                        else None
                    )
                    nargs = (
                        keywords["nargs"].value
                        if isinstance(keywords.get("nargs"), ast.Constant)
                        else None
                    )
                    takes_value = (
                        action not in ("store_true", "store_false", "count", "help")
                        and nargs != "?"
                    )
                    for arg in node.args:
                        if (
                            isinstance(arg, ast.Constant)
                            and isinstance(arg.value, str)
                            and arg.value.startswith("-")
                        ):
                            self.options_by_path.setdefault(base, {})[
                                arg.value.split("=", 1)[0]
                            ] = takes_value
                    return None
                return None
            if isinstance(func, ast.Name):
                if func.id.endswith("Parser"):
                    # `parser = _Parser(...)` / `ArgumentParser(...)` 对应根解析器。
                    return ()
                if func.id in self.functions:
                    return self.call_helper(func.id, node, paths, consts)
            return None
        if isinstance(node, ast.Name):
            if node.id in consts:
                return consts[node.id]
            return paths.get(node.id)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        return None

    def call_helper(
        self,
        name: str,
        call: ast.Call,
        paths: Mapping[str, tuple[str, ...]],
        consts: Mapping[str, str],
    ) -> Any:
        func, captured_paths, captured_consts = self.functions[name]
        local_paths = dict(captured_paths)
        local_consts = dict(captured_consts)
        params = [arg.arg for arg in func.args.args]
        for param, arg in zip(params, call.args):
            value = self.literal(arg, consts)
            if isinstance(value, str):
                local_consts[param] = value
            else:
                local_paths.pop(param, None)
        returned = self.walk(func.body, local_paths, local_consts)
        return returned.value if isinstance(returned, _Return) else None


def _parse_function(tree: ast.Module, name: str) -> ast.FunctionDef | None:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    return None


def _check_main_dispatch(source: str) -> bool:
    """严格验证 `__main__.py` 入口块直接调用从 `.cli` 导入的 `main()`。

    只接受 `if __name__ == "__main__":` 内 `main()` / `sys.exit(main())` /
    `raise SystemExit(main())` 形式；不接受条件为假的分支、`main` 重绑定或未调用的函数体。
    """
    tree = ast.parse(source)
    imports_main = any(
        isinstance(node, ast.ImportFrom)
        and (node.module == "cli" or (node.module or "").endswith(".cli"))
        and any(alias.name == "main" for alias in node.names)
        for node in tree.body
    )
    if not imports_main:
        return False
    # main 不得被重新绑定（包括赋值、for/with 目标、函数/类定义）。
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)) and node.id == "main":
            return False
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == "main":
            return False

    def _is_main_call(node: ast.AST | None) -> bool:
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "main"
        )

    def _is_exit_wrapper(stmt: ast.stmt) -> bool:
        if isinstance(stmt, ast.Expr) and _is_main_call(stmt.value):
            return True
        if isinstance(stmt, ast.Raise) and isinstance(stmt.exc, ast.Call):
            func = stmt.exc.func
            if isinstance(func, ast.Name) and func.id == "SystemExit":
                return len(stmt.exc.args) == 1 and _is_main_call(stmt.exc.args[0])
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            func = stmt.value.func
            if isinstance(func, ast.Attribute) and func.attr == "exit":
                return len(stmt.value.args) == 1 and _is_main_call(stmt.value.args[0])
        return False

    # 只认模块顶层直接分派或 `if __name__ == "__main__":` 入口块，不认未调用的函数体。
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(node, ast.If) and isinstance(node.test, ast.Compare):
            test = node.test
            if (
                isinstance(test.left, ast.Name)
                and test.left.id == "__name__"
                and len(test.ops) == 1
                and isinstance(test.ops[0], ast.Eq)
                and len(test.comparators) == 1
                and isinstance(test.comparators[0], ast.Constant)
                and test.comparators[0].value == "__main__"
                and len(node.body) == 1
                and _is_exit_wrapper(node.body[0])
            ):
                return True
        # 顶层直接 `main()` / `sys.exit(main())` / `raise SystemExit(main())`。
        if _is_exit_wrapper(node) or (isinstance(node, ast.Expr) and _is_main_call(node.value)):
            return True
    return False


def _extract_commands(tree: ast.Module) -> list[str]:
    """读取 `examples/full_demo/cli.py` 的 `COMMANDS` 元组/列表中的模块名。"""
    for node in tree.body:
        target_name: str | None = None
        value: ast.expr | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                target_name = target.id
                value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_name = node.target.id
            value = node.value
        if target_name == "COMMANDS" and isinstance(value, (ast.Tuple, ast.List)):
            return [elt.id for elt in value.elts if isinstance(elt, ast.Name)]
    return []


def full_demo_command_paths(
    root: Path,
) -> tuple[set[tuple[str, ...]], dict[tuple[str, ...], dict[str, bool]], list[str]]:
    """静态解析 full_demo 的完整命令路径集合与按路径登记的选项。"""
    problems: list[str] = []
    paths: set[tuple[str, ...]] = set()
    options_by_path: dict[tuple[str, ...], dict[str, bool]] = {}
    cli_path = root / FULL_DEMO_DIR / "cli.py"
    demo_entry = root / FULL_DEMO_DIR / "__main__.py"
    if not cli_path.is_file() or not demo_entry.is_file():
        return paths, options_by_path, [f"full_demo 不存在或不完整：{FULL_DEMO_DIR}"]
    cli_tree = ast.parse(cli_path.read_text(encoding="utf-8"), filename=str(cli_path))
    commands = _extract_commands(cli_tree)
    if not commands:
        return paths, options_by_path, ["full_demo/cli.py 未找到 COMMANDS 注册表"]
    for module_name in commands:
        module_path = root / FULL_DEMO_COMMANDS / f"{module_name}.py"
        if not module_path.is_file():
            problems.append(f"COMMANDS 指向的模块不存在：{module_path.relative_to(root).as_posix()}")
            continue
        module_tree = ast.parse(
            module_path.read_text(encoding="utf-8"), filename=str(module_path)
        )
        register = _parse_function(module_tree, "register")
        if register is None:
            problems.append(f"full_demo 命令模块缺少 register()：{module_name}.py")
            continue
        interp = _ArgparseInterp()
        interp.walk(register.body, {"subparsers": ()}, {})
        if interp.ambiguous:
            problems.append(f"full_demo 命令模块 {module_name}.py 的条件注册分支无法静态判定")
        paths |= interp.paths
        for path, specs in interp.options_by_path.items():
            options_by_path.setdefault(path, {}).update(specs)
    demo_main = demo_entry.read_text(encoding="utf-8")
    if not _check_main_dispatch(demo_main):
        problems.append("full_demo/__main__.py 未分派到 cli.main()")
    return paths, options_by_path, problems


def plugin_cli_command_paths(
    root: Path,
) -> tuple[set[tuple[str, ...]], dict[tuple[str, ...], dict[str, bool]], list[str]]:
    """静态解析 `python -m loop_graph_core.plugins` 的完整子命令路径与选项。"""
    cli_path = root / PLUGINS_CLI
    if not cli_path.is_file():
        return set(), {}, [f"插件 CLI 不存在：{PLUGINS_CLI.as_posix()}"]
    tree = ast.parse(cli_path.read_text(encoding="utf-8"), filename=str(cli_path))
    build_parser = _parse_function(tree, "build_parser")
    if build_parser is None:
        return set(), {}, ["插件 CLI 缺少 build_parser()"]
    interp = _ArgparseInterp()
    interp.walk(build_parser.body, {}, {})
    problems = []
    if interp.ambiguous:
        problems.append("插件 CLI 的条件注册分支无法静态判定")
    main_path = root / PLUGINS_CLI.parent / "__main__.py"
    if not main_path.is_file() or not _check_main_dispatch(main_path.read_text(encoding="utf-8")):
        problems.append("loop_graph_core/plugins/__main__.py 未分派到 cli.main()")
    return interp.paths, interp.options_by_path, problems


def _option_specs(paths: Sequence[Path]) -> dict[str, bool]:
    """收集 argparse `add_argument` 声明的选项 -> 是否需要值。"""
    specs: dict[str, bool] = {}
    for path in paths:
        if not path.is_file():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_argument"
            ):
                continue
            flags = [
                arg.value
                for arg in node.args
                if isinstance(arg, ast.Constant)
                and isinstance(arg.value, str)
                and arg.value.startswith("-")
            ]
            if not flags:
                continue
            keywords = {kw.arg: kw.value for kw in node.keywords}
            action = (
                keywords["action"].value
                if isinstance(keywords.get("action"), ast.Constant)
                else None
            )
            nargs = (
                keywords["nargs"].value
                if isinstance(keywords.get("nargs"), ast.Constant)
                else None
            )
            takes_value = action not in ("store_true", "store_false", "count", "help") and nargs != "?"
            for flag in flags:
                specs[flag.split("=", 1)[0]] = takes_value
    return specs


# --- demo 命令目标校验 --------------------------------------------------------


def _match_command(
    label: str,
    tokens: Sequence[str],
    paths: set[tuple[str, ...]],
    option_specs: Mapping[str, bool],
    fail_empty: bool,
) -> list[str]:
    """核对完整命令路径与所有选项开关；`--help` 允许指向已注册路径或其前缀。"""
    problems: list[str] = []
    clean: list[str] = []
    help_requested = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--help":
            help_requested = True
            index += 1
            continue
        if token.startswith("-"):
            option = token.split("=", 1)[0]
            if option not in option_specs:
                problems.append(f"{label}: 未声明的选项 {option!r}")
            elif "=" not in token and option_specs[option]:
                if index + 1 >= len(tokens) or tokens[index + 1].startswith("-"):
                    problems.append(f"{label}: 选项 {option!r} 缺少必需值")
                else:
                    index += 1
            index += 1
            continue
        clean.append(token)
        index += 1
    path = tuple(clean)
    if not clean:
        if fail_empty and not help_requested and not problems:
            problems.append(f"{label}: 缺少子命令路径")
        return problems
    if path not in paths and not (
        help_requested and any(registered[: len(path)] == path for registered in paths)
    ):
        problems.append(f"{label}: 未注册的完整命令路径：{' '.join(clean)!r}")
    return problems


def _leading_command(tokens: Sequence[str], global_specs: Mapping[str, bool]) -> str:
    """跳过前置全局选项及其值后，返回真正的子命令 token。"""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--help":
            index += 1
            continue
        if token.startswith("-"):
            option = token.split("=", 1)[0]
            if "=" not in token and global_specs.get(option, False):
                index += 1
            index += 1
            continue
        return token
    return ""


def check_demo_target(root: Path, demo: str) -> list[str]:
    """静态校验一条 `demo` 命令字符串的目标与完整路径。"""
    tokens = demo.split()
    if len(tokens) < 2 or tokens[0] != "python":
        return [f"{demo!r}: 不支持的 demo 命令（需以 python 开头）"]
    if len(tokens) >= 3 and tokens[1] == "-m" and tokens[2] == "full_demo":
        paths, options_by_path, problems = full_demo_command_paths(root)
        if problems:
            return [f"{demo!r}: {item}" for item in problems]
        command_tokens = tokens[3:]
        global_specs = _option_specs([root / FULL_DEMO_DIR / "cli.py", root / FULL_DEMO_DIR / "common.py"])
        top = _leading_command(command_tokens, global_specs)
        option_specs = dict(global_specs)
        # 只叠加该命令所属模块的选项，避免跨模块误放行；仍保留 global specs。
        for path, specs in options_by_path.items():
            if top and path and path[0] == top:
                option_specs.update(specs)
        return _match_command(
            f"{demo!r} (full_demo)", command_tokens, paths, option_specs, fail_empty=True
        )
    if len(tokens) >= 3 and tokens[1] == "-m" and tokens[2] == "loop_graph_core.plugins":
        paths, options_by_path, problems = plugin_cli_command_paths(root)
        if problems:
            return [f"{demo!r}: {item}" for item in problems]
        option_specs = _option_specs([root / PLUGINS_CLI])
        option_specs.update({k: v for specs in options_by_path.values() for k, v in specs.items()})
        return _match_command(
            f"{demo!r} (plugins CLI)", tokens[3:], paths, option_specs, fail_empty=True
        )
    if tokens[1].startswith("scripts/"):
        script_rel = tokens[1]
        script = root / script_rel
        if not script.is_file():
            return [f"{demo!r}: 脚本不存在：{script_rel}"]
        return _match_command(
            f"{demo!r} (script)", tokens[2:], {()}, _option_specs([script]), fail_empty=False
        )
    return [
        (
            f"{demo!r}: 不支持的 demo 命令（支持 python -m full_demo ... / "
            "python -m loop_graph_core.plugins ... / python scripts/...）"
        )
    ]


# --- 测试选择器校验 ----------------------------------------------------------


def _is_fixture_decorator(decorator: ast.expr) -> bool:
    if isinstance(decorator, ast.Call):
        decorator = decorator.func
    if isinstance(decorator, ast.Attribute):
        return decorator.attr == "fixture"
    return isinstance(decorator, ast.Name) and decorator.id == "fixture"


def _test_function_names(path: Path) -> set[str]:
    """只认模块级、未被 `@pytest.fixture` 标记的 `def test_*`。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test_")
        and not any(_is_fixture_decorator(d) for d in node.decorator_list)
    }


def _check_test_selector(root: Path, label: str, test: str, selector: Any) -> list[str]:
    if not isinstance(selector, str) or not selector:
        return [f"{label}: 缺少 test_selector（格式 <test 文件>::<def test_...>）"]
    parts = selector.split("::")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return [f"{label}: test_selector 格式非法：{selector!r}（应形如 tests/x.py::test_y）"]
    selector_file, function_name = parts
    if selector_file != test:
        return [f"{label}: test_selector 文件与 test 不一致：{selector_file!r} != {test!r}"]
    if not function_name.startswith("test_"):
        return [f"{label}: test_selector 必须指向 def test_...：{function_name!r}"]
    if function_name not in _test_function_names(root / test):
        return [f"{label}: test_selector 指向的测试函数不存在：{selector}"]
    return []


# --- 覆盖清单校验 -------------------------------------------------------------


def _check_area(root: Path, index: int, area: Any, listed: list[str]) -> list[str]:
    if not isinstance(area, Mapping):
        return [f"areas[{index}]: 必须是对象"]
    raw_label = area.get("area")
    label = raw_label if isinstance(raw_label, str) and raw_label else f"areas[{index}]"
    problems: list[str] = []

    modules = area.get("modules")
    if (
        not isinstance(modules, list)
        or not modules
        or not all(isinstance(item, str) and item for item in modules)
    ):
        problems.append(f"{label}: modules 必须是非空字符串列表")
    else:
        for item in modules:
            if item.endswith(("/", "\\")):
                problems.append(
                    f"{label}: modules 必须是精确文件路径，禁止目录前缀：{item!r}"
                )
                continue
            listed.append(item)
            if not (root / item).is_file():
                problems.append(f"{label}: modules 文件不存在：{item}")

    demo = area.get("demo")
    if not isinstance(demo, str) or not demo:
        problems.append(f"{label}: 缺少 demo 命令字符串")
    else:
        problems.extend(f"{label}: {item}" for item in check_demo_target(root, demo))

    test = area.get("test")
    if not isinstance(test, str) or not test:
        problems.append(f"{label}: 缺少 test 文件路径")
    elif not (root / test).is_file():
        problems.append(f"{label}: test 文件不存在：{test}")
    else:
        problems.extend(
            _check_test_selector(root, label, test, area.get("test_selector"))
        )

    demo_files = area.get("demo_files", [])
    if not isinstance(demo_files, list) or not all(
        isinstance(item, str) and item for item in demo_files
    ):
        problems.append(f"{label}: demo_files 必须是字符串列表")
    else:
        for item in demo_files:
            if not (root / item).is_file():
                problems.append(f"{label}: demo_files 路径不存在：{item}")
    return problems


def check_manifest(
    manifest_path: Path | None = None, *, root: Path | None = None
) -> list[str]:
    """校验覆盖清单；返回问题列表，空列表 = 通过。"""
    base = Path(root).resolve() if root is not None else REPO_ROOT
    path = Path(manifest_path) if manifest_path is not None else (
        base / FULL_DEMO_DIR / "DEMO_COVERAGE.json"
    )
    if not path.is_file():
        return [f"覆盖清单不存在：{path}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"覆盖清单无法解析：{exc}"]
    if not isinstance(data, Mapping):
        return ["覆盖清单顶层必须是 JSON 对象"]
    problems: list[str] = []
    if data.get("schema") != 1:
        problems.append(f"schema 必须为 1，实际：{data.get('schema')!r}")
    areas = data.get("areas")
    if not isinstance(areas, list) or not areas:
        problems.append("areas 必须是非空列表")
        return problems

    listed: list[str] = []
    for index, area in enumerate(areas):
        problems.extend(_check_area(base, index, area, listed))

    src_prefix = "src/loop_graph_core/"
    discovered = public_modules(base)
    listed_src = [item for item in listed if item.startswith(src_prefix)]
    missing, extra = compare_modules(discovered, listed_src)
    for module in missing:
        problems.append(
            f"未登记的公开模块（新增模块必须登记 demo/test 映射）：{module}"
        )
    for module in extra:
        problems.append(f"清单登记的 src 模块不存在或非公开（文件已删/改名？）：{module}")
    return problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="demo sync gate (D16)")
    parser.add_argument("--manifest", default=None, help="覆盖清单路径（缺省 DEMO_COVERAGE.json）")
    parser.add_argument("--root", default=None, help="仓库根（缺省本脚本所在仓库）")
    args = parser.parse_args(list(argv) if argv is not None else None)
    root = Path(args.root).resolve() if args.root else REPO_ROOT
    manifest_path = Path(args.manifest) if args.manifest else (
        root / FULL_DEMO_DIR / "DEMO_COVERAGE.json"
    )
    problems = check_manifest(manifest_path, root=root)
    if problems:
        print(f"FAIL: demo sync check found {len(problems)} problem(s):", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        print(
            "Rule (D16): 新增/修改框架公开能力必须同步 demo 与测试，并登记 DEMO_COVERAGE.json。"
            " 本规则仅约束 loop-graph-core 框架仓；下游仓按需自行决定，不受本门禁约束。",
            file=sys.stderr,
        )
        return 1
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    modules = public_modules(root)
    print(
        f"PASS: demo sync ok ({len(modules)} public modules, {len(data['areas'])} areas; "
        "scope=loop-graph-core only)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
