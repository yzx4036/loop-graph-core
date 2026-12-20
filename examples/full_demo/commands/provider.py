"""provider 子命令：登录状态的查询与断言（多 provider fake backend）。

只查登录状态、不读凭据、不发子进程：CLI 全程使用两个 fake 后端
（OpenCode 与 Acme），演示 `LoginBackend` 协议的多后端聚合、归一化精确匹配
与未登录时的可操作指引（`opencode auth login`）。

- `list`：聚合所有后端的 Integration 列表；
- `status <name>`：归一化精确匹配，输出 `ProviderLoginStatus.to_dict()`；
- `require <name>`：已登录输出状态；未登录退出码 1（错误含登录指引）。
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping

from loop_graph_core.cli import emit_json
from loop_graph_core.provider_login import (
    Integration,
    LoginBackend,
    list_integrations,
    provider_login_status,
    require_provider_login,
)

from ..common import SubParsers

#: 内置 fake OpenCode 后端的数据：
#: stored（已登录）、environment（已登录）、oauth（未知来源：列出但不算登录）。
FAKE_OPENCODE_INTEGRATIONS: tuple[Integration, ...] = (
    Integration(integration="OpenCode Go", label="OpenCode_gmail", source="stored", backend="opencode"),
    Integration(integration="DeepSeek", label="DeepSeek", source="environment", backend="opencode"),
    Integration(integration="Legacy", label="legacy", source="oauth", backend="opencode"),
)
#: 第二个 fake 后端的数据：演示换一个 backend 名即可接入聚合。
FAKE_ACME_INTEGRATIONS: tuple[Integration, ...] = (
    Integration(integration="Acme Cloud", label="Acme", source="stored", backend="acme"),
)


class FakeOpenCodeBackend:
    """内置 fake OpenCode 后端：固定表格，不读凭据、不发子进程。"""

    name = "opencode"

    def list_integrations(self, env: Mapping[str, str]) -> list[Integration]:
        return list(FAKE_OPENCODE_INTEGRATIONS)


class FakeAcmeBackend:
    """第二个 fake 后端：只需 `name` + `list_integrations` 就符合 `LoginBackend` 协议。"""

    name = "acme"

    def list_integrations(self, env: Mapping[str, str]) -> list[Integration]:
        return list(FAKE_ACME_INTEGRATIONS)


def fake_backends() -> list[LoginBackend]:
    """demo 后端顺序：OpenCode 在前、Acme 在后（聚合顺序即后端顺序）。"""
    return [FakeOpenCodeBackend(), FakeAcmeBackend()]


# --- 子命令 ------------------------------------------------------------------


def _cmd_list(args: argparse.Namespace) -> int:
    """聚合多后端的集成列表（某个后端失败时框架静默跳过，返回其余结果）。"""
    emit_json([item.to_dict() for item in list_integrations(backends=fake_backends())])
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    """归一化精确匹配：`opencode-go` 命中 "OpenCode Go"，`opencode` 不命中。"""
    emit_json(provider_login_status(args.name, backends=fake_backends()).to_dict())
    return 0


def _cmd_require(args: argparse.Namespace) -> int:
    """已登录输出状态；未登录抛 `ProviderLoginError`（退出码 1，含登录指引）。"""
    emit_json(require_provider_login(args.name, backends=fake_backends()).to_dict())
    return 0


def register(subparsers: SubParsers) -> None:
    group = subparsers.add_parser("provider", help="provider 登录状态（fake 多后端，不读凭据）")
    sub = group.add_subparsers(dest="provider_command", required=True)

    list_p = sub.add_parser("list", help="列出集成的登录状态")
    list_p.set_defaults(func=_cmd_list)

    status_p = sub.add_parser("status", help="查询单个 provider（归一化精确匹配）")
    status_p.add_argument("name", help="provider 名（如 opencode-go / deepseek）")
    status_p.set_defaults(func=_cmd_status)

    require_p = sub.add_parser("require", help="断言 provider 已登录（未登录退出码 1）")
    require_p.add_argument("name", help="provider 名（如 opencode-go）")
    require_p.set_defaults(func=_cmd_require)
