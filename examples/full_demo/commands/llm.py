"""llm 子命令：MockChatLLM 结构化响应、fake SSE 流与错误脱敏演示。"""

from __future__ import annotations

import argparse
import json
from unittest.mock import patch

from loop_graph_core.cli import emit_json
from loop_graph_core.llm import (
    MockChatLLM,
    StructuredChatAdapter,
    classify_status,
)
from loop_graph_core.redact import redact_secrets

from ..common import SubParsers


class _FakeSSEResponse:
    """仅含预置 SSE 行的上下文响应对象，不创建 socket 或访问外网。"""

    def __init__(self, chunks: tuple[str, ...]) -> None:
        self.headers = {"Content-Type": "text/event-stream"}
        self._lines = iter(
            line.encode("utf-8")
            for chunk in chunks
            for line in (
                f'data: {json.dumps({"choices": [{"delta": {"content": chunk}}]}, ensure_ascii=False)}\n',
                "\n",
            )
        )
        self.closed = False

    def __enter__(self) -> _FakeSSEResponse:  # noqa: PYI034 - 保持 Python 3.10 兼容
        return self

    def __exit__(self, *_exc: object) -> None:
        self.closed = True

    def __iter__(self):
        return self._lines


def _cmd_mock(_args: argparse.Namespace) -> int:
    """由 MockChatLLM 提供结构化对象，并经 StructuredChatAdapter 解析返回。"""
    chat = MockChatLLM({"summary": {"answer": "本地 mock 结构化结果", "confidence": 0.95}})
    adapter = StructuredChatAdapter(chat)
    result = adapter.complete("summary", {"topic": "loop-graph-core"}, case_id="demo")
    emit_json({"provider": "mock", "structured": result})
    return 0


def _cmd_stream(_args: argparse.Namespace) -> int:
    """注入 fake urlopen SSE 响应，保留逐块流式结果且完全离线。"""
    from loop_graph_core.llm import OpenAICompatLLM

    response = _FakeSSEResponse(("本地", " fake SSE", " 流式输出"))
    chat = OpenAICompatLLM(
        base_url="http://fake.invalid/v1",
        api_key="demo-key",
        model="fake-model",
        max_retries=0,
    )
    with patch("loop_graph_core.llm.urllib.request.urlopen", return_value=response):
        chunks = list(chat.stream("system", "user"))
    emit_json({"provider": "fake-sse", "chunks": chunks, "text": "".join(chunks)})
    return 0


def _cmd_error(_args: argparse.Namespace) -> int:
    """演示 HTTP 401 错误分类，并将错误文本里的假密钥脱敏。"""
    error_type = classify_status(401).__name__
    source = "HTTP 401: api_key=sk-demo-secret-1234567890ABCDE"
    sanitized = redact_secrets(source)
    emit_json(
        {
            "status": 401,
            "error_type": error_type,
            "error": sanitized,
            "redacted": "***" in sanitized,
            "secret_exposed": "sk-demo-secret" in sanitized,
        }
    )
    return 0


def register(subparsers: SubParsers) -> None:
    """注册 mock、fake SSE stream 与错误分类脱敏命令。"""
    group = subparsers.add_parser("llm", help="LLM mock / 流式 / 错误脱敏（迭代 15 已实现）")
    sub = group.add_subparsers(dest="llm_command", required=True)
    for name, help_text, handler in (
        ("mock", "结构化 mock 输出", _cmd_mock),
        ("stream", "fake SSE 流式输出", _cmd_stream),
        ("error", "错误分类与假凭据脱敏", _cmd_error),
    ):
        child = sub.add_parser(name, help=help_text)
        child.set_defaults(func=handler)
