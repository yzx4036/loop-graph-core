"""统一的 skip 理由族：环境依赖 / 可选依赖 / 平台 / 配置缺失，各自成族不混用。

每个理由都以「族名：」开头，`pytest -rs` 的输出可直接按前缀归类：

- 环境依赖：缺外部可执行文件（patch、node）；
- 可选依赖：缺可选 Python 包（langgraph、websocket-client）；
- 平台：仅 Windows / 仅 POSIX / 当前平台或权限不支持；
- 配置缺失：真实集成用例需要显式环境配置（不属于上面三族）。
"""

from __future__ import annotations

# --- 族 1：环境依赖（缺外部可执行文件） ---------------------------------------

MISSING_PATCH = "环境依赖：未找到 system 'patch' 可执行文件"
MISSING_NODE = "环境依赖：未找到 node 可执行文件"

# --- 族 2：可选依赖（缺可选 Python 包） ----------------------------------------

MISSING_LANGGRAPH = "可选依赖：未安装 langgraph（跳过双引擎一致性比较）"
MISSING_WEBSOCKET = "可选依赖：未安装 websocket-client（cdp extra）"

# --- 族 3：平台 -----------------------------------------------------------------

WINDOWS_ONLY = "平台：仅 Windows 可用（.cmd 垫片 / 进程树 / 可执行解析）"
POSIX_ONLY = "平台：仅 POSIX 可用（路径解析 / 符号链接语义）"
PLATFORM_UNSUPPORTED = "平台：当前平台 / 权限不支持（符号链接）"


# --- 族 4：配置缺失（真实集成用例） ---------------------------------------------


def config_missing(detail: str) -> str:
    """配置缺失族的理由文本：`配置缺失：<detail>`。"""
    return f"配置缺失：{detail}"
