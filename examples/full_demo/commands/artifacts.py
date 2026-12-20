"""artifacts 子命令：在线程目录收集产物、写清单并导出副本。"""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

from loop_graph_core.artifacts import (
    collect_artifacts,
    export_artifacts,
    write_manifest,
)
from loop_graph_core.cli import emit_json, runtime_error

from ..common import SubParsers


def _cmd_demo(args: argparse.Namespace) -> int:
    """建立演示线程目录并完成 collect → manifest → export。"""
    root = args.home / ".full-demo" / "artifacts"
    root.mkdir(parents=True, exist_ok=True)
    thread_dir = Path(tempfile.mkdtemp(prefix="thread-demo-", dir=root))
    export_dir = root / "exports" / thread_dir.name
    try:
        (thread_dir / "report.md").write_text("# Demo artifact\n\n本地生成。\n", encoding="utf-8")
        nested = thread_dir / "data"
        nested.mkdir()
        (nested / "metrics.json").write_text(
            json.dumps({"samples": 3, "status": "complete"}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        manifest = collect_artifacts(thread_dir)
        manifest_path = write_manifest(thread_dir, manifest)
        exported = export_artifacts(thread_dir, export_dir)
        # artifacts.json 属于线程提交元数据，框架 collect 会排除它；导出时显式写同一清单副本。
        exported_manifest_path = write_manifest(export_dir, exported)
        if not exported_manifest_path.is_file():
            raise RuntimeError("导出目录缺少 artifacts.json 清单")
        emit_json(
            {
                "status": "ok",
                "thread_dir": str(thread_dir),
                "manifest_path": str(manifest_path),
                "manifest": manifest,
                "export_dir": str(export_dir),
                "exported_manifest_path": str(exported_manifest_path),
                "exported": exported,
                "export_contains_manifest": exported_manifest_path.is_file(),
            }
        )
    except (OSError, RuntimeError, ValueError) as exc:
        return runtime_error(str(exc))
    return 0


def register(subparsers: SubParsers) -> None:
    """注册产物 collect / manifest / export 演示。"""
    group = subparsers.add_parser("artifacts", help="线程产物清单与导出（迭代 15 已实现）")
    sub = group.add_subparsers(dest="artifacts_command", required=True)
    demo = sub.add_parser("demo", help="创建线程产物、清单并导出")
    demo.set_defaults(func=_cmd_demo, needs_home=True)
