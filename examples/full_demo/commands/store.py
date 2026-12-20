"""store 子命令：线程 state、快照、差异、回滚、并发锁与体积守卫。

快照、比较与回滚直接调用框架 `loop_graph_core.store` API；所有写操作遵循
调用方持有线程锁的契约。`lock` 用两个独立 Python 子进程并发读改写同一 state，
在锁内追加不同 writer 标记，完成后验证两笔更新都保留。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from loop_graph_core.cli import emit_json, runtime_error, thread_id_arg
from loop_graph_core.clock import SystemClock
from loop_graph_core.store import (
    MAX_STATE_BYTES,
    StateTooLargeError,
    compare_snapshots,
    load_history,
    load_snapshot,
    load_state,
    restore_snapshot,
    save_snapshot,
    save_state,
    thread_dir,
    thread_lock,
)

from ..common import APP_DIR, SubParsers


def _directory(args: argparse.Namespace) -> Path:
    """解析全局 `--home` 下的 `.full-demo` 线程目录。"""
    return thread_dir(args.home, args.thread_id, APP_DIR)


def _cmd_snapshot(args: argparse.Namespace) -> int:
    """给已有 state 追加一轮不可变快照。"""
    directory = _directory(args)
    with thread_lock(directory):
        state = load_state(directory)
        number = save_snapshot(directory, state, clock=SystemClock())
    emit_json({"status": "ok", "thread_id": args.thread_id, "snapshot": number, "phase": state.get("phase")})
    return 0


def _cmd_history(args: argparse.Namespace) -> int:
    """列出线程的快照历史摘要。"""
    history = load_history(_directory(args))
    emit_json({"thread_id": args.thread_id, "snapshots": history, "count": len(history)})
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    """输出两次快照之间逐 state 键的差异。"""
    changes = compare_snapshots(_directory(args), args.from_snapshot, args.to_snapshot)
    emit_json(
        {
            "thread_id": args.thread_id,
            "from": args.from_snapshot,
            "to": args.to_snapshot,
            "changes": changes,
        }
    )
    return 0


def _cmd_rollback(args: argparse.Namespace) -> int:
    """回滚到指定快照并立即回读验证（status 由框架规范为 awaiting_approval）。"""
    directory = _directory(args)
    with thread_lock(directory):
        expected = dict(load_snapshot(directory, args.snapshot))
        expected["status"] = "awaiting_approval"
        restored = restore_snapshot(directory, args.snapshot)
        actual = load_state(directory)
    if actual != expected or actual != restored:
        raise RuntimeError(f"rollback 回读不一致：expected={expected!r} actual={actual!r}")
    emit_json(
        {
            "status": "ok",
            "thread_id": args.thread_id,
            "snapshot": args.snapshot,
            "verified": True,
            "state": actual,
        }
    )
    return 0


_LOCK_WRITER = r'''
import sys
import time
from pathlib import Path
from loop_graph_core.store import LockTimeoutError, load_state, save_state, thread_lock

directory = Path(sys.argv[1])
writer = sys.argv[2]
events = Path(sys.argv[3])
ready_path = events / (writer + ".ready")
go_path = events / "go"
locked_path = events / "a-locked"
release_path = events / "release"
attempt_path = events / "b-contended"
ready_path.write_text("ready", encoding="utf-8")
deadline = time.monotonic() + 20
while not go_path.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
if not go_path.exists():
    raise RuntimeError("等待启动屏障超时")
if writer == "writer-a":
    with thread_lock(directory, timeout_s=15):
        state = load_state(directory)
        state["writers"] = list(state.get("writers", [])) + [writer]
        save_state(directory, state)
        locked_path.write_text("locked", encoding="utf-8")
        deadline = time.monotonic() + 20
        while not release_path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        if not release_path.exists():
            raise RuntimeError("等待锁竞争确认超时")
else:
    deadline = time.monotonic() + 20
    while not locked_path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    if not locked_path.exists():
        raise RuntimeError("writer-a 未进入临界区")
    try:
        with thread_lock(directory, timeout_s=0.2):
            raise RuntimeError("锁未阻止并发进入临界区")
    except LockTimeoutError:
        attempt_path.write_text("confirmed", encoding="utf-8")
    with thread_lock(directory, timeout_s=15):
        state = load_state(directory)
        state["writers"] = list(state.get("writers", [])) + [writer]
        save_state(directory, state)
'''

def _cmd_lock(args: argparse.Namespace) -> int:
    """两个子进程经就绪屏障竞争独立演示线程的锁，验证串行化且不污染业务 state。"""
    demo_thread_id = f"{args.thread_id}-lock-demo"
    directory = thread_dir(args.home, demo_thread_id, APP_DIR)
    with thread_lock(directory):
        save_state(directory, {"thread_id": demo_thread_id, "writers": []})

    events = directory / ".lock-demo-events"
    events.mkdir(parents=True, exist_ok=True)
    for event_file in events.iterdir():
        if event_file.is_file():
            event_file.unlink()
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", _LOCK_WRITER, str(directory), writer, str(events)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
        for writer in ("writer-a", "writer-b")
    ]
    outcomes: list[dict[str, Any]] = []
    try:
        deadline = time.monotonic() + 20
        for writer in ("writer-a", "writer-b"):
            ready = events / f"{writer}.ready"
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            if not ready.exists():
                raise RuntimeError(f"{writer} 未在超时内就绪")
        (events / "go").write_text("go", encoding="utf-8")
        deadline = time.monotonic() + 20
        while not (events / "b-contended").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        if not (events / "b-contended").exists():
            raise RuntimeError("第二个 writer 未确认在持锁期间遭遇锁竞争")
        (events / "release").write_text("release", encoding="utf-8")
        for process in processes:
            stdout, stderr = process.communicate(timeout=30)
            outcomes.append({"exit_code": process.returncode, "stdout": stdout, "stderr": stderr})
    except subprocess.TimeoutExpired as exc:
        for process in processes:
            process.kill()
        for process in processes:
            process.communicate()
        raise RuntimeError("lock 子进程超时，无法完成并发写入") from exc

    failures = [item for item in outcomes if item["exit_code"] != 0]
    if failures:
        raise RuntimeError(f"lock 子进程失败：{failures}")
    actual = load_state(directory).get("writers", [])
    if sorted(actual) != ["writer-a", "writer-b"]:
        raise RuntimeError(f"并发写入丢失或重复：writers={actual!r}")
    emit_json(
        {
            "status": "ok",
            "thread_id": args.thread_id,
            "demo_thread_id": demo_thread_id,
            "processes": len(processes),
            "writers": actual,
            "no_lost_updates": True,
        }
    )
    return 0


def _cmd_size(args: argparse.Namespace) -> int:
    """演示默认 256 KB 体积守卫：超限写入应抛 `StateTooLargeError` 且不落 state。"""
    directory = _directory(args)
    oversized = {"thread_id": args.thread_id, "payload": "x" * MAX_STATE_BYTES}
    with thread_lock(directory):
        state_path = directory / "state.json"
        existed_before = state_path.is_file()
        before = state_path.read_bytes() if existed_before else None
        try:
            save_state(directory, oversized)
        except StateTooLargeError as error:
            exists_after = state_path.is_file()
            unchanged = (exists_after and existed_before and state_path.read_bytes() == before) or (
                not exists_after and not existed_before
            )
            if not unchanged:
                return runtime_error("体积守卫失败：超限写入新增或修改了 state.json")
            error_message = str(error)
        else:
            return runtime_error("体积守卫失败：超 256 KB state 未抛出 StateTooLargeError")
        emit_json(
            {
                "status": "expected-error",
                "thread_id": args.thread_id,
                "error_type": "StateTooLargeError",
                "limit_bytes": MAX_STATE_BYTES,
                "message": error_message,
                "state_written": False,
                "state_existed_before": existed_before,
                "state_preserved": existed_before and unchanged,
            }
        )
        return 0


def register(subparsers: SubParsers) -> None:
    """注册线程存储子命令：snapshot / history / diff / rollback / lock / size。"""
    group = subparsers.add_parser("store", help="线程存储：快照 / diff / rollback / lock / size")
    sub = group.add_subparsers(dest="store_command", required=True)

    snapshot = sub.add_parser("snapshot", help="给已有线程 state 打快照")
    snapshot.add_argument("thread_id", type=thread_id_arg)
    snapshot.set_defaults(func=_cmd_snapshot, needs_home=True)

    history = sub.add_parser("history", help="列出线程快照历史")
    history.add_argument("thread_id", type=thread_id_arg)
    history.set_defaults(func=_cmd_history, needs_home=True)

    diff = sub.add_parser("diff", help="比较两个快照的 state 差异")
    diff.add_argument("thread_id", type=thread_id_arg)
    diff.add_argument("from_snapshot", type=int)
    diff.add_argument("to_snapshot", type=int)
    diff.set_defaults(func=_cmd_diff, needs_home=True)

    rollback = sub.add_parser("rollback", help="回滚到指定快照并回读验证")
    rollback.add_argument("thread_id", type=thread_id_arg)
    rollback.add_argument("snapshot", type=int)
    rollback.set_defaults(func=_cmd_rollback, needs_home=True)

    lock = sub.add_parser("lock", help="两个子进程并发写同一线程，验证锁不丢更新")
    lock.add_argument("thread_id", type=thread_id_arg)
    lock.set_defaults(func=_cmd_lock, needs_home=True)

    size = sub.add_parser("size", help="演示 256 KB state 体积守卫")
    size.add_argument("thread_id", type=thread_id_arg)
    size.set_defaults(func=_cmd_size, needs_home=True)
