"""测试基座：确定性 AST 守卫与交互适配器 fake（下游直接复用）。

- `find_nondeterminism_violations`：解析源码里的 import 别名，按「模块 + 属性路径」
  判定是否直接调用了非确定性来源（random 模块级函数、secrets、uuid4、
  datetime.now/utcnow/today、time.time）。字符串扫描会被
  `import random as r` / `from time import time as t` 绕过，AST 不会。
- `scan_nondeterminism`：对整个源码目录跑守卫，可声明豁免文件。
- `FakeInteraction`：可切换 TTY、预置回答、记录提示与通知的交互 fake。

提取自 game-design-workbench `tests/test_determinism.py` 与 `tests/conftest.py`；
下游可用它守住自己的确定性契约（时间与随机数只能来自注入的 clock / rng）。
"""

from __future__ import annotations

import ast
from collections.abc import Collection, Sequence
from pathlib import Path

#: 禁止的「模块 + 属性」路径前缀：
#: - secrets 全部禁止；uuid4、datetime.now/utcnow/today、date.today、time.time 禁止；
#: - random 除 random.Random（单一 RNG 实例）外全部禁止。
FORBIDDEN_EXACT: frozenset[tuple[str, ...]] = frozenset(
    {
        ("secrets",),
        ("uuid", "uuid4"),
        ("datetime", "datetime", "now"),
        ("datetime", "datetime", "utcnow"),
        ("datetime", "datetime", "today"),
        ("datetime", "date", "today"),
        ("time", "time"),
    }
)
#: random 模块的确定性特例：random.Random 及其实例方法。
RANDOM_MODULE = "random"
RANDOM_ALLOWED = ("Random",)


def _bindings(tree: ast.AST) -> dict[str, tuple[str, ...]]:
    """收集 import / from-import 的本地名 → 模块路径绑定。"""
    bindings: dict[str, tuple[str, ...]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    bindings[alias.asname] = (alias.name,)
                else:
                    root = alias.name.split(".")[0]
                    bindings[root] = (root,)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                if alias.name == "*":
                    continue
                bindings[alias.asname or alias.name] = (node.module, alias.name)
    return bindings


def _path_of(node: ast.expr, bindings: dict[str, tuple[str, ...]]) -> tuple[str, ...] | None:
    """把 `r.choice` / `dt.datetime.now` 之类的名字链解析成模块路径。"""
    attrs: list[str] = []
    current: ast.expr = node
    while isinstance(current, ast.Attribute):
        attrs.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    attrs.reverse()
    return bindings.get(current.id, (current.id,)) + tuple(attrs)


def _is_forbidden(path: tuple[str, ...]) -> bool:
    if path[0] == RANDOM_MODULE:
        # 只有 random.Random(...) 及其实例方法允许。
        return not (len(path) >= 2 and path[1] in RANDOM_ALLOWED)
    return any(path[: len(forbidden)] == forbidden for forbidden in FORBIDDEN_EXACT)


def find_nondeterminism_violations(source: str) -> list[str]:
    """解析源码字符串，返回违规调用的路径列表（空列表 = 通过）。"""
    tree = ast.parse(source)
    bindings = _bindings(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            path = _path_of(node, bindings)
            if path is not None and _is_forbidden(path):
                violations.append(".".join(path))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            # from-import 的裸名（如 `from time import time; time()`）。
            binding = bindings.get(node.id)
            if binding is not None and len(binding) >= 2 and _is_forbidden(binding):
                violations.append(".".join(binding))
    return list(dict.fromkeys(violations))


def scan_nondeterminism(root: str | Path, *, exempt: Collection[str | Path] = ()) -> list[str]:
    """扫描目录下全部 `.py`，返回 `相对路径: 违规路径` 列表（空 = 通过）。"""
    base = Path(root)
    exempt_paths = {Path(item).resolve() for item in exempt}
    offenders: list[str] = []
    for path in sorted(base.rglob("*.py")):
        if path.resolve() in exempt_paths:
            continue
        for violation in find_nondeterminism_violations(path.read_text(encoding="utf-8")):
            offenders.append(f"{path.relative_to(base)}: {violation}")
    return offenders


class FakeInteraction:
    """测试用交互适配器：可切换 TTY、预置回答，并记录提示与通知。"""

    def __init__(self, *, interactive: bool = False, answers: Sequence[str] = ()) -> None:
        self.interactive = interactive
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.notices: list[str] = []

    def is_interactive(self) -> bool:
        return self.interactive

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.answers:
            raise AssertionError(f"未预置回答：{prompt!r}")
        return self.answers.pop(0)

    def notice(self, message: str) -> None:
        self.notices.append(message)
