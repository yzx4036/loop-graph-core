"""调试协议基类：与传输无关的 DAP / CDP 客户端。"""

from __future__ import annotations

from .cdp import CDPClient, CDPError, CDPTransport
from .dap import DAPClient, DAPError, encode_message, read_message

__all__ = [
    "CDPClient",
    "CDPError",
    "CDPTransport",
    "DAPClient",
    "DAPError",
    "encode_message",
    "read_message",
]
