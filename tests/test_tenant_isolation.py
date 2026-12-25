"""多租户隔离（#44，ADR 18）：tenant_app_dir / validate_tenant_id 与命名空间隔离。

覆盖：
- `tenant_app_dir(None)` / 缺省行为与旧布局完全一致；
- 非法 tenant_id 一律拒绝（空、`..`、斜杠、保留设备名、超长、结尾点）；
- 两个租户的 threads / thread_dir / repo_lock_dir 不同且互不嵌套；
- 同一 thread_id 在两个租户下互不冲突，各自 state 互不可见；
- session 入口以 scoped app_dir 定位：读不到对方的线程；
- 线程锁与仓库锁随租户隔离，互不阻塞。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from loop_graph_core import tenant_app_dir as exported_tenant_app_dir
from loop_graph_core import validate_tenant_id as exported_validate_tenant_id
from loop_graph_core.errors import LoopGraphError, StorageFailure
from loop_graph_core.session import ThreadNotFoundError, inspect_thread
from loop_graph_core.store import (
    DEFAULT_APP_DIR,
    StateTooLargeError,
    StoreError,
    TenantIdError,
    load_state,
    repo_lock_dir,
    save_state,
    tenant_app_dir,
    thread_dir,
    thread_lock,
    threads_root,
    validate_tenant_id,
)

THREAD_ID = "loop-20261225T000000Z-ab12"


def test_package_exports_tenant_primitives():
    assert exported_tenant_app_dir is tenant_app_dir
    assert exported_validate_tenant_id is validate_tenant_id
    assert issubclass(TenantIdError, ValueError)
    assert issubclass(TenantIdError, StorageFailure)
    assert issubclass(TenantIdError, LoopGraphError)


def test_tenant_app_dir_is_backward_compatible():
    # tenant_id 缺省 / None：原样返回 app_dir（无租户，旧行为不变）。
    assert tenant_app_dir() == DEFAULT_APP_DIR
    assert tenant_app_dir(tenant_id=None) == DEFAULT_APP_DIR
    assert tenant_app_dir(".my-app") == ".my-app"
    assert tenant_app_dir(".my-app", None) == ".my-app"


def test_tenant_app_dir_scopes_namespace():
    assert tenant_app_dir(tenant_id="acme") == f"{DEFAULT_APP_DIR}/tenants/acme"
    assert tenant_app_dir(".my-app", "acme") == ".my-app/tenants/acme"


@pytest.mark.parametrize("tenant_id", ["a", "Acme", "acme-1", "acme.v2", "T" * 64, "org_42"])
def test_valid_tenant_ids_pass(tenant_id):
    assert validate_tenant_id(tenant_id) == tenant_id
    scoped = tenant_app_dir(tenant_id=tenant_id)
    assert scoped.endswith(f"/tenants/{tenant_id}")


@pytest.mark.parametrize(
    "tenant_id",
    [
        "",
        " ",
        ".",
        "..",
        "../other",
        "a/b",
        "a\\b",
        "-acme",
        ".acme",
        "nul",
        "CON",
        "nul.txt",
        "com1",
        "lpt9",
        "acme.",
        "acme ",
        "T" * 65,
        "租户",
    ],
)
def test_invalid_tenant_ids_are_rejected(tenant_id):
    with pytest.raises(TenantIdError):
        validate_tenant_id(tenant_id)
    with pytest.raises(TenantIdError):
        tenant_app_dir(tenant_id=tenant_id)


def test_tenant_ids_out_of_band_are_rejected():
    # 保留设备名与结尾点各有明确诊断（与 thread_id 同口径）。
    with pytest.raises(TenantIdError, match="保留设备名"):
        validate_tenant_id("nul")
    with pytest.raises(TenantIdError, match="结尾"):
        validate_tenant_id("acme.")
    for bad in (None, 123):
        with pytest.raises(TenantIdError):
            validate_tenant_id(bad)  # type: ignore[arg-type]


def test_tenant_paths_differ_and_do_not_nest(tmp_path: Path):
    dir_a = tenant_app_dir(tenant_id="tenant-a")
    dir_b = tenant_app_dir(tenant_id="tenant-b")
    root_a = threads_root(tmp_path, dir_a)
    root_b = threads_root(tmp_path, dir_b)
    tdir_a = thread_dir(tmp_path, THREAD_ID, dir_a)
    tdir_b = thread_dir(tmp_path, THREAD_ID, dir_b)
    lock_a = repo_lock_dir(tmp_path, tmp_path / "repo", app_dir=dir_a)
    lock_b = repo_lock_dir(tmp_path, tmp_path / "repo", app_dir=dir_b)

    assert root_a != root_b
    assert tdir_a != tdir_b
    assert lock_a != lock_b
    for left, right in (
        (root_a, root_b),
        (root_b, root_a),
        (tdir_a, tdir_b),
        (tdir_b, tdir_a),
        (lock_a, lock_b),
        (lock_b, lock_a),
    ):
        assert not left.is_relative_to(right)
    # 租户目录都在 home/<app_dir>/tenants/ 下，而不是默认线程根。
    assert tdir_a.is_relative_to(tmp_path / DEFAULT_APP_DIR / "tenants" / "tenant-a")
    assert tdir_a != thread_dir(tmp_path, THREAD_ID)
    assert lock_a != repo_lock_dir(tmp_path, tmp_path / "repo")


def test_same_thread_id_is_isolated_across_tenants(tmp_path: Path):
    dir_a = tenant_app_dir(tenant_id="tenant-a")
    dir_b = tenant_app_dir(tenant_id="tenant-b")
    tdir_a = thread_dir(tmp_path, THREAD_ID, dir_a)
    tdir_b = thread_dir(tmp_path, THREAD_ID, dir_b)

    save_state(tdir_a, {"thread_id": THREAD_ID, "owner": "a"})
    assert not tdir_b.exists()
    with pytest.raises(StoreError):
        load_state(tdir_b)

    save_state(tdir_b, {"thread_id": THREAD_ID, "owner": "b"})
    assert load_state(tdir_a)["owner"] == "a"
    assert load_state(tdir_b)["owner"] == "b"
    assert tdir_a != tdir_b


def test_session_entry_cannot_read_other_tenant(tmp_path: Path):
    dir_a = tenant_app_dir(tenant_id="tenant-a")
    dir_b = tenant_app_dir(tenant_id="tenant-b")
    save_state(thread_dir(tmp_path, THREAD_ID, dir_a), {"thread_id": THREAD_ID, "phase": "review"})

    seen = inspect_thread(tmp_path, THREAD_ID, app_dir=dir_a)
    assert seen["phase"] == "review"
    with pytest.raises(ThreadNotFoundError):
        inspect_thread(tmp_path, THREAD_ID, app_dir=dir_b)
    # 默认（无租户）命名空间也看不到租户目录下的线程。
    with pytest.raises(ThreadNotFoundError):
        inspect_thread(tmp_path, THREAD_ID)


def test_thread_and_repo_locks_are_isolated(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOOP_THREAD_LOCK_TIMEOUT", "0.3")
    dir_a = tenant_app_dir(tenant_id="tenant-a")
    dir_b = tenant_app_dir(tenant_id="tenant-b")
    tdir_a = thread_dir(tmp_path, THREAD_ID, dir_a)
    tdir_b = thread_dir(tmp_path, THREAD_ID, dir_b)
    lock_a = repo_lock_dir(tmp_path, tmp_path / "repo", app_dir=dir_a)
    lock_b = repo_lock_dir(tmp_path, tmp_path / "repo", app_dir=dir_b)

    # 持有 tenant-a 的线程锁与仓库锁时，tenant-b 的同名锁仍可立即获取。
    with thread_lock(tdir_a), thread_lock(lock_a):
        with thread_lock(tdir_b), thread_lock(lock_b):
            pass


def test_state_size_guard_still_works_under_tenant_scope(tmp_path: Path):
    scoped = tenant_app_dir(tenant_id="acme")
    directory = thread_dir(tmp_path, THREAD_ID, scoped)
    with pytest.raises(StateTooLargeError):
        save_state(directory, {"payload": "x" * 1000}, max_bytes=64)
    assert not directory.exists()
