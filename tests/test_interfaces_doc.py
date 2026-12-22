"""文档对账（D01 / M1 / M3）：03-interfaces 的示例必须真实成立。

- 每个 `loop_graph_core` 导入都必须在真实包里存在，且模块集合与导入总数被**锁定**
  （文档悄悄变薄、删掉一个导入都会失败）；
- 代码块必须能解析：语法错误直接失败，不静默跳过；
- 示例里对框架函数的调用必须与**真实签名**匹配（参数名 / 数量漂移即失败）；
- §1.7–§1.9 的示例必须能在干净命名空间里**独立执行**（无未定义名称）。
"""

from __future__ import annotations

import ast
import importlib
import inspect
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

DOC = Path(__file__).resolve().parents[1] / "docs" / "design" / "03-interfaces.md"

#: 必须在文档里出现的框架模块（锁定范围：增删都要同步本表）。
EXPECTED_MODULES = frozenset(
    {
        "loop_graph_core.artifacts",
        "loop_graph_core.cli",
        "loop_graph_core.decision",
        "loop_graph_core.errors",
        "loop_graph_core.gate",
        "loop_graph_core.graph",
        "loop_graph_core.interaction",
        "loop_graph_core.llm",
        "loop_graph_core.observability",
        "loop_graph_core.runtime",
        "loop_graph_core.session",
        "loop_graph_core.store",
        "loop_graph_core.testing",
        "loop_graph_core.toolkit",
    }
)
#: 文档里的框架导入名总数（锁定范围：删掉文档导入会失败）。
EXPECTED_IMPORT_COUNT = 153
#: 必须能独立执行的小节（干净命名空间，同一小节的块共享）。
RUNNABLE_SECTIONS = ("### 1.7", "### 1.8", "### 1.9")
#: 至少检查这么多个框架函数调用（签名对账不能悄悄变成空操作）。
MIN_CHECKED_CALLS = 10


def _doc() -> str:
    return DOC.read_text(encoding="utf-8")


def _python_blocks(text: str) -> list[str]:
    """文档里全部 ```python 代码块。"""
    return re.findall(r"```python\n(.*?)```", text, re.DOTALL)


def _trees(blocks: list[str]) -> Iterator[ast.Module]:
    """逐块解析；语法错误直接失败（文档代码块必须是合法 Python）。"""
    for block in blocks:
        try:
            yield ast.parse(block)
        except SyntaxError as exc:
            pytest.fail(f"03-interfaces 的 python 代码块不是合法 Python：{exc}\n{block[:400]}")


def _framework_imports(trees: Iterator[ast.Module] | list[ast.Module]) -> Iterator[tuple[str, str | None]]:
    """产出 `(模块名, 属性名|None)`（相对导入不算）。"""
    for tree in trees:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    yield alias.name, None
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                for alias in node.names:
                    yield node.module, alias.name


def test_documented_imports_exist_and_are_locked():
    """导入必须存在，且模块集合与总数被锁定（防止文档悄悄变薄）。"""
    trees = list(_trees(_python_blocks(_doc())))
    entries = [
        (module, attribute)
        for module, attribute in _framework_imports(trees)
        if module.startswith("loop_graph_core")
    ]
    modules = {module for module, _ in entries}
    assert modules == EXPECTED_MODULES, (
        f"模块集合漂移：多 {sorted(modules - EXPECTED_MODULES)} "
        f"少 {sorted(EXPECTED_MODULES - modules)}"
    )
    assert len(entries) == EXPECTED_IMPORT_COUNT, (
        f"框架导入数从 {EXPECTED_IMPORT_COUNT} 变为 {len(entries)}：同步文档与测试"
    )
    for module_name, attribute in entries:
        module = importlib.import_module(module_name)
        if attribute is not None and attribute != "*":
            assert hasattr(module, attribute), f"03-interfaces 引用了不存在的入口：{module_name}.{attribute}"


def _bound_callables(tree: ast.Module) -> dict[str, object]:
    """块内导入绑定的真实对象（只认框架导入）。"""
    bound: dict[str, object] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module
            and node.level == 0
            and node.module.startswith("loop_graph_core")
        ):
            module = importlib.import_module(node.module)
            for alias in node.names:
                target = getattr(module, alias.name, None)
                if target is not None:
                    bound[alias.asname or alias.name] = target
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("loop_graph_core"):
                    bound[alias.asname or alias.name.split(".")[0]] = importlib.import_module(alias.name)
    return bound


def test_documented_calls_match_signatures():
    """示例里对框架函数的调用必须与真实签名匹配（参数名 / 数量漂移即失败）。"""
    checked = 0
    for tree in _trees(_python_blocks(_doc())):
        bound = _bound_callables(tree)
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            target = bound.get(node.func.id)
            if target is None or not callable(target):
                continue
            if any(isinstance(arg, ast.Starred) for arg in node.args) or any(
                keyword.arg is None for keyword in node.keywords
            ):
                continue  # *args / **kwargs：无法静态核对
            signature = inspect.signature(target)
            signature.bind(*[object()] * len(node.args), **{kw.arg: object() for kw in node.keywords})
            checked += 1
    assert checked >= MIN_CHECKED_CALLS, f"签名对账只覆盖了 {checked} 个调用：示例结构变了？"


def _section(text: str, heading_prefix: str) -> str:
    """取 `### ...` 小节正文（到下一个二/三级标题为止）。"""
    pattern = re.compile(
        rf"^{re.escape(heading_prefix)}[^\n]*\n(.*?)(?=^##|\Z)", re.MULTILINE | re.DOTALL
    )
    match = pattern.search(text)
    assert match is not None, f"找不到小节：{heading_prefix}"
    return match.group(1)


@pytest.mark.parametrize("heading", RUNNABLE_SECTIONS)
def test_runnable_examples_execute(heading):
    """M1：§1.7–§1.9 的示例在干净命名空间里独立执行（无未定义名称 / 签名错误）。"""
    blocks = _python_blocks(_section(_doc(), heading))
    assert blocks, f"{heading} 应有 python 示例"
    namespace: dict[str, object] = {}
    for block in blocks:
        exec(compile(block, f"03-interfaces {heading}", "exec"), namespace)  # noqa: S102 - 执行本仓文档自己的示例
