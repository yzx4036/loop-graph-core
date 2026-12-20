"""调试协议基类：与传输无关的 DAP 客户端（CDP 在后续迭代接入）。"""

from __future__ import annotations

from .dap import DAPClient, DAPError, encode_message, read_message

__all__ = ["DAPClient", "DAPError", "encode_message", "read_message"]
