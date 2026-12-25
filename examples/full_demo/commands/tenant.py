"""tenant 子命令：演示多租户隔离原语（`tenant_app_dir` / `validate_tenant_id`）。

两个租户使用 `tenant_app_dir` 映射到不同命名空间，同名 thread_id 各自落盘、
互不可见；非法租户名由 `validate_tenant_id` 结构化拒绝。
"""

from __future__ import annotations

import argparse
import tempfile
from pathlib import Path
from typing import Any

from loop_graph_core.cli import emit_json
from loop_graph_core.store import (
    StoreError,
    TenantIdError,
    load_state,
    save_state,
    tenant_app_dir,
    thread_dir,
    validate_tenant_id,
)

from ..common import APP_DIR, SubParsers

#: 演示用的两个租户与共享线程 id。
TENANT_A = "tenant-a"
TENANT_B = "tenant-b"
THREAD_ID = "tenant-demo-1"
REJECTED_TENANT = "../escape"


def _cmd_demo(args: argparse.Namespace) -> int:
    """在两个租户命名空间下写同名线程，验证路径隔离与非法租户名拒绝。"""
    home = args.home if args.home is not None else Path(tempfile.mkdtemp(prefix="full-demo-tenant-"))
    app_a = tenant_app_dir(APP_DIR, TENANT_A)
    app_b = tenant_app_dir(APP_DIR, TENANT_B)
    validate_tenant_id(TENANT_A)
    validate_tenant_id(TENANT_B)

    dir_a = thread_dir(home, THREAD_ID, app_a)
    dir_b = thread_dir(home, THREAD_ID, app_b)
    save_state(dir_a, {"thread_id": THREAD_ID, "owner": TENANT_A})

    try:
        load_state(dir_b)
        isolated_before_write = False
    except StoreError:
        isolated_before_write = True

    save_state(dir_b, {"thread_id": THREAD_ID, "owner": TENANT_B})
    nested = dir_a.is_relative_to(dir_b) or dir_b.is_relative_to(dir_a)

    try:
        validate_tenant_id(REJECTED_TENANT)
        rejected: dict[str, Any] | None = None
    except TenantIdError as exc:
        rejected = {"tenant_id": REJECTED_TENANT, "error_type": type(exc).__name__, "message": str(exc)}

    emit_json(
        {
            "status": "ok",
            "home": str(home),
            "tenants": [TENANT_A, TENANT_B],
            "app_dirs": {TENANT_A: app_a, TENANT_B: app_b},
            "thread_dirs": {TENANT_A: str(dir_a), TENANT_B: str(dir_b)},
            "same_thread_id": THREAD_ID,
            "paths_differ": dir_a != dir_b,
            "nested": nested,
            "isolated_before_write": isolated_before_write,
            "states": {
                TENANT_A: load_state(dir_a),
                TENANT_B: load_state(dir_b),
            },
            "rejected": rejected,
        }
    )
    return 0


def register(subparsers: SubParsers) -> None:
    """注册多租户隔离最小演示。"""
    group = subparsers.add_parser("tenant", help="多租户隔离原语（tenant_app_dir / validate_tenant_id）")
    sub = group.add_subparsers(dest="tenant_command", required=True)
    demo = sub.add_parser("demo", help="两个租户同名线程路径隔离与非法租户名拒绝")
    demo.set_defaults(func=_cmd_demo)
