"""store 增强项：体积上限可配、快照元数据可注入、空闲线程目录清理，
以及 #48 的存储边界（替换重试 / 锁 deadline / 注册表生命周期 / 持久性等级 /
保留名与路径安全）。"""

from __future__ import annotations

import gc
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from loop_graph_core.clock import FixedClock
from loop_graph_core.store import (
    FAILURE_FILE,
    STATE_FILE,
    LockTimeoutError,
    StateTooLargeError,
    StoreError,
    ThreadIdError,
    UnsafePathError,
    load_failure,
    load_history,
    load_state,
    safe_path,
    save_json_atomic,
    save_snapshot,
    save_state,
    thread_dir,
    thread_lock,
    validate_thread_id,
)

CLOCK = FixedClock(datetime(2026, 12, 18, 3, 0, 0, tzinfo=timezone.utc))


def test_save_state_max_bytes_leaves_old_file(tmp_path):
    directory = tmp_path / "thread"
    save_state(directory, {"ok": 1})
    with pytest.raises(StateTooLargeError):
        save_state(directory, {"payload": "x" * 1000}, max_bytes=64)
    assert load_state(directory) == {"ok": 1}


def test_snapshot_meta_is_injected(tmp_path):
    directory = tmp_path / "thread"
    save_snapshot(directory, {"phase": "review"}, clock=CLOCK, meta={"verdict": "go"})
    entry = load_history(directory)[0]
    assert entry["verdict"] == "go"
    assert entry["phase"] == "review"
    assert entry["n"] == 1
    # meta 不得覆盖框架维护的字段。
    save_snapshot(directory, {"phase": "gate"}, clock=CLOCK, meta={"n": 99, "phase": "bogus"})
    second = load_history(directory)[1]
    assert second["n"] == 2
    assert second["phase"] == "gate"


def test_thread_lock_cleanup_if_unused(tmp_path):
    import os

    directory = tmp_path / "thread"
    with thread_lock(directory, cleanup_if_unused=True):
        assert directory.is_dir()
    if os.name == "nt":
        # Windows：被持有的锁文件无法删除，清理是 best-effort（可留只含 .lock 的目录）。
        assert not directory.exists() or [p.name for p in directory.iterdir()] == [".lock"]
    else:
        assert not directory.exists()


def test_thread_lock_keeps_used_directory(tmp_path):
    directory = tmp_path / "thread"
    save_state(directory, {"ok": 1})
    with thread_lock(directory, cleanup_if_unused=True):
        pass
    assert (directory / STATE_FILE).is_file()


def test_thread_dir_app_dir_parameter(tmp_path):
    directory = thread_dir(tmp_path, "t1", app_dir=".my-app")
    assert directory == tmp_path.resolve() / ".my-app" / "threads" / "t1"


def test_repo_lock_dir_is_per_repository(tmp_path):
    from loop_graph_core.store import repo_lock_dir

    first = repo_lock_dir(tmp_path, tmp_path / "repo-a")
    assert first == repo_lock_dir(tmp_path, tmp_path / "repo-a")
    assert first.name.startswith("repo-")
    assert first != repo_lock_dir(tmp_path, tmp_path / "repo-b")
    assert first.parent.name == "locks"


# --- G03：Windows 读句柄挡住 os.replace ----------------------------------------


def test_save_state_retries_past_reader_handle(tmp_path, monkeypatch):
    """G03/M1：读句柄短暂占用 state.json 时，写者重试后成功且落最新值。"""
    import loop_graph_core.store as store_mod

    directory = tmp_path / "thread"
    save_state(directory, {"n": 1})
    holder = open(directory / STATE_FILE, encoding="utf-8")  # noqa: SIM115 - 故意跨 save_state 持有句柄
    attempts = []
    real_replace = os.replace

    def counting_replace(source, target):
        attempts.append(1)
        return real_replace(source, target)

    monkeypatch.setattr(store_mod.os, "replace", counting_replace)

    def release_later():
        time.sleep(0.15)
        holder.close()

    thread = threading.Thread(target=release_later, daemon=True)
    thread.start()
    try:
        save_state(directory, {"n": 2})  # 旧行为：Windows 上 PermissionError
    finally:
        thread.join(timeout=10)
        if not holder.closed:
            holder.close()
    assert load_state(directory) == {"n": 2}
    if sys.platform == "win32":
        assert len(attempts) > 1  # Windows 上确实经历了重试
    else:
        assert len(attempts) == 1  # POSIX 上 rename 不受读句柄影响


def test_save_state_retries_past_reader_process(tmp_path):
    """G03 跨进程：另一个进程持读句柄时写者仍成功。"""
    directory = tmp_path / "thread"
    save_state(directory, {"n": 1})
    script = (
        "import sys, time\n"
        "handle = open(sys.argv[1], encoding='utf-8')\n"
        "print('opened', flush=True)\n"
        "time.sleep(0.4)\n"
        "handle.close()\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(directory / STATE_FILE)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout.readline().strip() == "opened"
        save_state(directory, {"n": 2})
    finally:
        process.wait(timeout=30)
    assert load_state(directory) == {"n": 2}


def test_save_state_wraps_replace_failure_as_store_error(tmp_path, monkeypatch):
    """G03：重试窗口耗尽后抛 StoreError（不是裸 OSError），旧文件保持不变，原异常在 __cause__。"""
    import loop_graph_core.store as store_mod

    directory = tmp_path / "thread"
    save_state(directory, {"n": 1})

    def refuse(source, target):
        raise PermissionError(13, "denied", str(target))

    monkeypatch.setattr(store_mod, "REPLACE_RETRY_S", 0.0)
    monkeypatch.setattr(store_mod, "_REPLACE_RETRIES", True)
    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(StoreError, match="替换失败") as info:
        save_state(directory, {"n": 2})
    assert isinstance(info.value.__cause__, PermissionError)
    monkeypatch.undo()
    assert load_state(directory) == {"n": 1}
    assert not list(directory.glob(".state-*.tmp"))  # 临时文件已清理


# --- M1：替换重试只限 Windows --------------------------------------------------


def test_replace_does_not_retry_outside_windows(tmp_path, monkeypatch):
    """M1：非 Windows 上第一次 PermissionError 原样抛出（不重试、不 sleep）。"""
    import loop_graph_core.store as store_mod

    calls = []
    sleeps = []

    def refuse(source, target):
        calls.append((source, target))
        raise PermissionError(13, "denied")

    monkeypatch.setattr(store_mod, "_REPLACE_RETRIES", False)
    monkeypatch.setattr(store_mod.os, "replace", refuse)
    monkeypatch.setattr(store_mod.time, "sleep", sleeps.append)
    with pytest.raises(PermissionError):
        store_mod._replace_with_retry(tmp_path / "a", tmp_path / "b")
    assert len(calls) == 1
    assert sleeps == []


def test_replace_retries_windows_shared_handle(tmp_path, monkeypatch):
    """M1：模拟 Windows 读句柄冲突：前两次失败后重试成功，调用次数可证。"""
    import loop_graph_core.store as store_mod

    attempts = []
    real_replace = os.replace

    def flaky(source, target):
        attempts.append(1)
        if len(attempts) <= 2:
            raise PermissionError(13, "denied")
        return real_replace(source, target)

    source = tmp_path / "a"
    target = tmp_path / "b"
    source.write_text("payload", encoding="utf-8")
    monkeypatch.setattr(store_mod, "_REPLACE_RETRIES", True)
    monkeypatch.setattr(store_mod.os, "replace", flaky)
    store_mod._replace_with_retry(source, target)
    assert len(attempts) == 3
    assert target.read_text(encoding="utf-8") == "payload"


# --- C02：线程锁两阶段共用一个 deadline ----------------------------------------


def test_thread_lock_total_wait_is_bounded(tmp_path):
    """C02：进程内 mutex 与 OS 锁共用一个 deadline：总等待 ≈ timeout，而不是 2×。"""
    from loop_graph_core.store import (
        _acquire_lock_fd,
        _process_lock_for,
        _release,
        _release_process_lock,
    )

    timeout = 0.8
    directory = tmp_path / "thread"
    lock_path = directory / ".lock"
    lock_path.parent.mkdir(parents=True)
    holder_fd = _acquire_lock_fd(lock_path, timeout=10)  # 模拟别的进程持 OS 锁
    held = threading.Event()

    def hold_mutex():
        mutex = _process_lock_for(lock_path)
        with mutex:
            held.set()
            time.sleep(0.6)
        _release_process_lock(lock_path)

    holder = threading.Thread(target=hold_mutex, daemon=True)
    holder.start()
    try:
        assert held.wait(timeout=10)
        started = time.monotonic()
        with pytest.raises(LockTimeoutError), thread_lock(directory, timeout_s=timeout):
            pass
        elapsed = time.monotonic() - started
    finally:
        holder.join(timeout=10)
        _release(holder_fd)
        os.close(holder_fd)
    # 旧实现：0.6（mutex）+ 0.8（OS）= ≈1.4s；新实现：≈0.8s。
    assert timeout * 0.85 <= elapsed < timeout + 0.3


def test_thread_lock_total_wait_is_bounded_cross_process(tmp_path):
    """C02 跨进程：OS 锁被另一个进程持有时，两阶段合计仍以 timeout 为界。"""
    from loop_graph_core.store import _process_lock_for, _release_process_lock

    timeout = 0.8
    directory = tmp_path / "thread"
    lock_path = directory / ".lock"
    lock_path.parent.mkdir(parents=True)
    script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from loop_graph_core.store import _acquire_lock_fd\n"
        "fd = _acquire_lock_fd(Path(sys.argv[1]), 10)\n"
        "print('locked', flush=True)\n"
        "time.sleep(1.2)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(lock_path)],
        stdout=subprocess.PIPE,
        text=True,
    )
    held = threading.Event()

    def hold_mutex():
        mutex = _process_lock_for(lock_path)
        with mutex:
            held.set()
            time.sleep(0.5)
        _release_process_lock(lock_path)

    holder = threading.Thread(target=hold_mutex, daemon=True)
    try:
        assert process.stdout.readline().strip() == "locked"
        holder.start()
        assert held.wait(timeout=10)
        started = time.monotonic()
        with pytest.raises(LockTimeoutError), thread_lock(directory, timeout_s=timeout):
            pass
        elapsed = time.monotonic() - started
    finally:
        holder.join(timeout=10)
        process.wait(timeout=30)
    # 旧实现会等到子进程释放（≈1.2s）；新实现 ≈0.8s。
    assert timeout * 0.85 <= elapsed < timeout + 0.3


# --- C06：进程内锁注册表的生命周期 ---------------------------------------------


def test_process_lock_registry_is_released(tmp_path):
    """C06：引用计数归零即移除条目；十万级不同键不累积内存。"""
    import tracemalloc

    from loop_graph_core.store import (
        _PROCESS_LOCKS,
        _PROCESS_LOCKS_REFS,
        _process_lock_for,
        _release_process_lock,
    )

    base = os.fspath(tmp_path)
    baseline = len(_PROCESS_LOCKS)

    _process_lock_for(Path(base) / "warm" / ".lock")
    _release_process_lock(Path(base) / "warm" / ".lock")

    tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    for index in range(100_000):
        # 用字符串键：Path 对象会命中原生 pathlib 的路径解析缓存，干扰本基准的读数。
        path = f"{base}/t{index}/.lock"
        _process_lock_for(path)
        _release_process_lock(path)
    gc.collect()
    after = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()

    assert len(_PROCESS_LOCKS) == baseline
    assert not _PROCESS_LOCKS_REFS
    # 读数：十万级不同键之后注册表归零，内存增量只有百字节量级。
    assert after - before < 64 * 1024


def test_process_lock_is_shared_while_referenced(tmp_path):
    """C06：仍有引用时同一路径必须复用同一把 mutex（不能提前移除）。"""
    from loop_graph_core.store import _process_lock_for, _release_process_lock

    path = tmp_path / "thread" / ".lock"
    first = _process_lock_for(path)
    second = _process_lock_for(path)
    assert first is second
    _release_process_lock(path)
    assert _process_lock_for(path) is first  # 还有一个引用：条目仍在
    _release_process_lock(path)
    _release_process_lock(path)


# --- C07：durability 等级 ------------------------------------------------------


def test_save_state_file_fsync_failure_keeps_old_state(tmp_path, monkeypatch):
    """C07：文件 fsync 失败 → 写入失败，但旧 state 完整、临时文件不残留。"""
    directory = tmp_path / "thread"
    save_state(directory, {"n": 1})

    def failing_fsync(fd):
        raise OSError("fsync failed")

    monkeypatch.setattr(os, "fsync", failing_fsync)
    with pytest.raises(OSError, match="fsync"):
        save_state(directory, {"n": 2})
    monkeypatch.undo()
    assert load_state(directory) == {"n": 1}
    assert not list(directory.glob(".state-*.tmp"))


def test_save_state_directory_fsync_failure_is_tolerated(tmp_path, monkeypatch):
    """C07：目录 fsync 只是「断电持久」的加成：失败不破坏「进程崩溃安全」的原子写。"""
    import stat as stat_mod

    directory = tmp_path / "thread"
    save_state(directory, {"n": 1})
    real_fsync = os.fsync

    def fsync_without_directories(fd):
        if stat_mod.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("directory fsync unsupported")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync_without_directories)
    save_state(directory, {"n": 2})  # 不因目录 fsync 失败而失败
    assert load_state(directory) == {"n": 2}


# --- 快照 / 回滚 / 事务日志的失败与恢复路径（T01：store 覆盖补强）----------------


def test_snapshot_compare_and_restore(tmp_path):
    """快照 diff / 回滚：state 回到目标快照并置 awaiting_approval，快照不删除。"""
    from loop_graph_core.store import (
        compare_snapshots,
        current_snapshot,
        list_snapshots,
        restore_snapshot,
    )

    directory = tmp_path / "thread"
    save_snapshot(directory, {"status": "running", "n": 1}, clock=CLOCK)
    save_snapshot(directory, {"status": "running", "n": 2}, clock=CLOCK)
    diff = compare_snapshots(directory, 1, 2)
    assert diff["n"] == {"from": 1, "to": 2}

    restored = restore_snapshot(directory, 1)
    assert restored == {"status": "awaiting_approval", "n": 1}
    assert load_state(directory) == restored
    assert current_snapshot(directory) == 1
    assert list_snapshots(directory) == [1, 2]  # 回滚不删除快照


def test_pending_rollback_is_the_effective_state_view(tmp_path):
    """回滚事务中断时，读者按事务日志看到目标快照的视图（不撕裂）。"""
    from loop_graph_core.store import (
        CURRENT_FILE,
        PENDING_FILE,
        finish_pending,
        iterations_dir,
        load_effective_state,
        save_json_atomic,
    )

    directory = tmp_path / "thread"
    save_snapshot(directory, {"status": "running", "n": 1}, clock=CLOCK)
    save_state(directory, {"status": "running", "n": 99})
    root = iterations_dir(directory)
    save_json_atomic(root, PENDING_FILE, {"op": "rollback", "n": 1})

    view = load_effective_state(directory)
    assert view == {"status": "awaiting_approval", "n": 1}

    finish_pending(directory)  # 补完事务后读回真实 state
    assert load_state(directory)["n"] == 1
    assert not (root / PENDING_FILE).exists()
    assert (root / CURRENT_FILE).is_file()


def test_snapshot_publish_failure_wraps_and_cleans(tmp_path, monkeypatch):
    """快照发布失败：StoreError，且不留半成品快照或事务日志。"""
    import loop_graph_core.store as store_mod

    directory = tmp_path / "thread"
    real_replace = os.replace

    def refuse_directory_rename(source, target):
        # 只拒绝「暂存目录 → iterations/<n>」这一步，前面的 JSON 原子写照常。
        if Path(source).is_dir():
            raise PermissionError(13, "denied", str(target))
        return real_replace(source, target)

    monkeypatch.setattr(store_mod, "REPLACE_RETRY_S", 0.0)
    monkeypatch.setattr(store_mod, "_REPLACE_RETRIES", True)
    monkeypatch.setattr(os, "replace", refuse_directory_rename)
    with pytest.raises(StoreError, match="快照发布失败"):
        save_snapshot(directory, {"n": 1}, clock=CLOCK)
    monkeypatch.undo()

    from loop_graph_core.store import PENDING_FILE, iterations_dir, list_snapshots

    assert list_snapshots(directory) == []
    assert not (iterations_dir(directory) / PENDING_FILE).exists()
    assert not list(iterations_dir(directory).glob(".staging-*"))


# --- G02：thread_id 的 Windows 保留名 / 尾点 -----------------------------------


def test_thread_id_rejects_windows_reserved_names(tmp_path):
    """G02（已复现：`nul` 的锁永远超时、`CON` 指向设备、`abc.` 与 `abc` 别名）。"""
    for bad in ("nul", "CON", "com1.txt", "aux", "LPT9.log", "con"):
        with pytest.raises(ThreadIdError, match="保留设备名"):
            validate_thread_id(bad)
        with pytest.raises(ThreadIdError):
            thread_dir(tmp_path, bad)


def test_thread_id_rejects_trailing_dot(tmp_path):
    for bad in ("abc.", "t1.."):
        with pytest.raises(ThreadIdError, match="结尾"):
            validate_thread_id(bad)
        with pytest.raises(ThreadIdError):
            thread_dir(tmp_path, bad)


def test_thread_id_normal_names_still_accepted(tmp_path):
    for good in ("t1", "loop-20261218T030000Z-abcd", "a.b_c-d"):
        assert validate_thread_id(good) == good
        assert thread_dir(tmp_path, good).name == good


# --- S03：持久化对象的生命周期路径安全 -----------------------------------------


def _symlink_or_skip(target: Path, link: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("平台不支持创建符号链接")


def test_persisted_objects_reject_symlinked_thread_dir(tmp_path):
    """S03：state / failure / snapshot / artifact 的读写统一拒绝链接根。"""
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    _symlink_or_skip(real, link)

    with pytest.raises(StoreError, match="符号链接"):
        save_state(link, {"n": 1})
    (real / STATE_FILE).write_text("{}", encoding="utf-8")
    with pytest.raises(StoreError, match="符号链接"):
        load_state(link)
    with pytest.raises(StoreError, match="符号链接"):
        load_failure(link)
    with pytest.raises(StoreError, match="符号链接"):
        save_json_atomic(link, "x.json", {})
    with pytest.raises(StoreError, match="符号链接"):
        save_snapshot(link, {"n": 1}, clock=CLOCK)


def test_safe_path_rejects_reserved_names_and_aliases(tmp_path):
    """S03：保留设备名 / 结尾点空格在产物路径上同样拒绝（全平台可移植）。"""
    for bad in ("nul", "a/nul.txt", "dir./x", "x ", "sub/CON.json"):
        with pytest.raises(UnsafePathError):
            safe_path(tmp_path, bad)
    assert safe_path(tmp_path, "ok/report.md") == (tmp_path / "ok" / "report.md").resolve()


def test_reserved_device_names_include_superscript_forms(tmp_path):
    """M2：COM¹/²/³、LPT¹/²/³ 与普通形式一样拒绝（大小写、带扩展名）。"""
    for bad in ("COM¹", "COM².txt", "COM³", "LPT¹", "LPT².log", "LPT³", "com¹.json", "lpt²"):
        with pytest.raises(UnsafePathError):
            safe_path(tmp_path, bad)
    assert safe_path(tmp_path, "commander.md") == (tmp_path / "commander.md").resolve()


@pytest.mark.parametrize(
    "exc_type",
    [pytest.param(OSError, id="oserror"), pytest.param(RuntimeError, id="runtimeerror")],
)
def test_safe_path_root_resolve_failure_raises_unsafe_path_error(tmp_path, monkeypatch, exc_type):
    """M3：根路径 resolve() 抛 OSError/RuntimeError 时统一包装为 UnsafePathError。"""
    root = tmp_path / "root"
    root.mkdir()
    real_resolve = Path.resolve
    failure = exc_type("root resolve failed")

    def fail_root_resolve(self, *args, **kwargs):
        if self == root:
            raise failure
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", fail_root_resolve)
    with pytest.raises(UnsafePathError, match="路径无法解析") as info:
        safe_path(root, "ok/report.md")
    assert info.value.__cause__ is failure


# --- M3 / M4：持久化对象的路径安全 ---------------------------------------------


def test_artifacts_reject_symlinked_thread_dir(tmp_path):
    """M3：artifact 的读 / 写 / 暂存入口与 state 一样拒绝链接根。"""
    from loop_graph_core.artifacts import (
        ArtifactPathError,
        collect_artifacts,
        export_artifacts,
        resolve_artifact,
        write_manifest,
    )
    from loop_graph_core.store import staged_artifacts

    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    _symlink_or_skip(real, link)

    with pytest.raises(ArtifactPathError):
        resolve_artifact(link, "x.txt")
    with pytest.raises(StoreError):
        collect_artifacts(link)
    with pytest.raises(StoreError):
        write_manifest(link)
    with pytest.raises(StoreError):
        export_artifacts(link, tmp_path / "out")
    with pytest.raises(StoreError), staged_artifacts(link, "node"):
        pass


def test_state_and_failure_object_links_are_rejected(tmp_path):
    """M3：state.json / failure.json 自身是符号链接时读取拒绝（不跟随）。"""
    directory = tmp_path / "thread"
    directory.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": 1}', encoding="utf-8")
    _symlink_or_skip(outside, directory / STATE_FILE)
    with pytest.raises(StoreError, match="符号链接"):
        load_state(directory)
    _symlink_or_skip(outside, directory / FAILURE_FILE)
    with pytest.raises(StoreError, match="符号链接"):
        load_failure(directory)


def test_root_swap_between_check_and_commit_does_not_write_through(tmp_path, monkeypatch):
    """M4：根检查之后被换成指向外部的链接：提交点复查拒绝，外部目标不被写入。"""
    import shutil
    import tempfile

    import loop_graph_core.store as store_mod

    directory = tmp_path / "thread"
    directory.mkdir()
    external = tmp_path / "external"
    external.mkdir()

    real_mkstemp = tempfile.mkstemp

    def swap_then_temp(*args, **kwargs):
        # 同步钩子：在根检查与实际文件访问之间换链。
        if not directory.is_symlink():
            shutil.rmtree(directory)
            os.symlink(external, directory, target_is_directory=True)
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(store_mod.tempfile, "mkstemp", swap_then_temp)
    with pytest.raises(StoreError, match="符号链接"):
        save_state(directory, {"n": 1})
    assert not (external / STATE_FILE).exists()  # 没有写穿到外部目标
    assert list(external.iterdir()) == []  # 临时文件也被清理


# --- M5：durability 降级信号 ----------------------------------------------------


def test_fresh_thread_dir_fsyncs_parent(tmp_path, monkeypatch):
    """M5：首次创建线程目录时父目录也被 fsync（目录项要落盘）。"""
    import loop_graph_core.store as store_mod

    synced = []
    real_fsync_dir = store_mod._fsync_dir
    monkeypatch.setattr(
        store_mod, "_fsync_dir", lambda d: synced.append(Path(d)) or real_fsync_dir(d)
    )
    directory = tmp_path / "threads" / "t1"
    save_state(directory, {"n": 1})
    assert directory.parent in synced
    assert directory in synced


def test_fsync_dir_failure_reports_degraded(tmp_path, monkeypatch):
    """M5：目录 fd 打不开时返回 False（降级信号），不抛异常。"""
    import loop_graph_core.store as store_mod

    real_open = os.open

    def open_without_directories(path, *args, **kwargs):
        if os.path.isdir(path):
            raise OSError("directory handles unsupported")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_without_directories)
    assert store_mod._fsync_dir(tmp_path) is False


def test_fsync_dir_reports_platform_capability(tmp_path):
    """M5：durability 等级如实报告：POSIX 目录可 fsync，Windows 无 stdlib 手段。"""
    import loop_graph_core.store as store_mod

    assert store_mod._fsync_dir(tmp_path) is (sys.platform != "win32")


# --- M6：mutex 分段等待 --------------------------------------------------------


def test_mutex_wait_continues_across_segments(tmp_path, monkeypatch):
    """M6：单次 mutex 等待上限小于总预算时，分段等到共享 deadline，不提前放弃。"""
    import loop_graph_core.store as store_mod
    from loop_graph_core.store import _process_lock_for, _release_process_lock

    monkeypatch.setattr(store_mod, "_MAX_MUTEX_WAIT_S", 0.1)  # 分段上限临时调小
    directory = tmp_path / "thread"
    lock_path = directory / ".lock"
    lock_path.parent.mkdir(parents=True)
    mutex = _process_lock_for(lock_path)
    held = threading.Event()

    def hold_mutex():
        with mutex:
            held.set()
            time.sleep(0.25)  # 跨过一个 0.1s 分段，但短于总 deadline 0.8

    holder = threading.Thread(target=hold_mutex, daemon=True)
    holder.start()
    try:
        assert held.wait(timeout=10)
        started = time.monotonic()
        with thread_lock(directory, timeout_s=0.8):
            elapsed = time.monotonic() - started
    finally:
        holder.join(timeout=10)
        _release_process_lock(lock_path)
    assert elapsed >= 0.2  # 真的等过了持有时间，而不是在第一个分段就超时
