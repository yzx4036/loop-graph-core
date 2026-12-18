"""节点与用户交互的适配器：交互判定、读取与提示输出都必须经它。

节点源码不得直接碰 `sys.stdin` / `input()` / `sys.stderr`（可测性与宿主无关）；
CLI 注入真实实现，测试注入 fake。

提取自 game-design-workbench `cli.py` 的 `_ConsoleInteraction` /
`_NonInteractiveInteraction`，公开为 `ConsoleInteraction` / `NonInteractiveInteraction`。
"""

from __future__ import annotations

import sys
from typing import Protocol


class Interaction(Protocol):
    """交互适配器契约：判定、读取与提示输出。"""

    def is_interactive(self) -> bool: ...

    def ask(self, prompt: str) -> str: ...

    def notice(self, message: str) -> None: ...


class ConsoleInteraction:
    """CLI 真实交互适配器：TTY 判断用 stdin，读取用 input()，提示写 stderr。"""

    def is_interactive(self) -> bool:
        stdin = sys.stdin
        isatty = getattr(stdin, "isatty", None)
        return bool(isatty and isatty())

    def ask(self, prompt: str) -> str:
        print(prompt, end="", file=sys.stderr)
        return input()

    def notice(self, message: str) -> None:
        print(message, file=sys.stderr)


class NonInteractiveInteraction:
    """`--non-interactive`：交互判定恒 False；真被追问就是运行错误（不得读 stdin）。"""

    def is_interactive(self) -> bool:
        return False

    def ask(self, prompt: str) -> str:
        raise RuntimeError(f"--non-interactive 不得读取 stdin：{prompt}")

    def notice(self, message: str) -> None:
        print(message, file=sys.stderr)
