"""subscription 子命令：检查 OpenCode Go 登录态并验证本地订阅服务。"""

from __future__ import annotations

import argparse
import json
import os
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence

from loop_graph_core.cli import emit_json, runtime_error
from loop_graph_core.provider_login import (
    LoginBackend,
    OpenCodeAuthBackend,
    ProviderLoginStatus,
    provider_login_status,
)
from loop_graph_core.subscription import ModelRef, OpenCodeServerLLM

from ..common import SubParsers

_URL_ENV = "LOOP_OPENCODE_SERVER_URL"
_AUTH_ENV = "LOOP_OPENCODE_AUTH"
_MODELS_PATH = "/api/model"
_CONFIG_HINT = (
    "请先运行 `opencode service status` 获取地址，并设置 "
    "LOOP_OPENCODE_SERVER_URL 与 LOOP_OPENCODE_AUTH。"
)


def _status(backends: Sequence[LoginBackend] | None = None) -> ProviderLoginStatus:
    """查询真实 OpenCode Go 登录态；参数仅供测试替换登录后端。"""
    return provider_login_status(
        "opencode-go", backends=backends if backends is not None else [OpenCodeAuthBackend()]
    )


def _cmd_status(_args: argparse.Namespace) -> int:
    """输出真实 opencode-go ProviderLoginStatus；CLI 探测失败由状态自身报告。"""
    emit_json(_status().to_dict())
    return 0


def _server_config(env: Mapping[str, str]) -> tuple[str, str] | None:
    """读取服务地址与完整 Authorization 头，不把值放进错误消息。"""
    base_url = env.get(_URL_ENV, "").strip().rstrip("/")
    authorization = env.get(_AUTH_ENV, "").strip()
    if not base_url or not authorization:
        return None
    return base_url, authorization


def _cmd_live(args: argparse.Namespace) -> int:
    """经本地 OpenCode server 请求一次真实生成，认证头不进入输出。"""
    config = _server_config(os.environ)
    if config is None:
        return runtime_error(f"缺少订阅服务配置。{_CONFIG_HINT}")
    base_url, authorization = config
    try:
        model = ModelRef.parse(args.model)
        llm = OpenCodeServerLLM(
            base_url=base_url,
            model=model,
            headers={"Authorization": authorization},
            login_provider="opencode-go",
        )
        text = llm.complete("", args.prompt)
    except (ValueError, RuntimeError) as exc:
        return runtime_error(str(exc))
    emit_json({"model": model.to_payload(), "text": text})
    return 0


def _cmd_models(_args: argparse.Namespace) -> int:
    """读取 /api/model，仅输出 opencode-go 的模型 id。"""
    config = _server_config(os.environ)
    if config is None:
        return runtime_error(f"缺少订阅服务配置。{_CONFIG_HINT}")
    base_url, authorization = config
    request = urllib.request.Request(
        f"{base_url}{_MODELS_PATH}",
        headers={"Authorization": authorization, "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return runtime_error("无法读取 OpenCode 模型列表；请确认本地服务地址与认证配置。")

    if not isinstance(payload, list):
        return runtime_error("OpenCode 模型列表响应格式无效。")
    ids = sorted(
        {
            item["id"]
            for item in payload
            if isinstance(item, dict)
            and item.get("providerID") == "opencode-go"
            and isinstance(item.get("id"), str)
        }
    )
    emit_json({"provider": "opencode-go", "models": ids})
    return 0


def register(subparsers: SubParsers) -> None:
    """注册 status、live 与 models 命令。"""
    group = subparsers.add_parser("subscription", help="OpenCode Go 订阅验证")
    sub = group.add_subparsers(dest="subscription_command", required=True)

    status = sub.add_parser("status", help="查询真实 opencode-go 登录态")
    status.set_defaults(func=_cmd_status)

    live = sub.add_parser("live", help="经本地 OpenCode 服务生成一次文本")
    live.add_argument("--model", required=True, help="provider/model[#variant]")
    live.add_argument("--prompt", required=True, help="发送给模型的提示文本")
    live.set_defaults(func=_cmd_live)

    models = sub.add_parser("models", help="列出 opencode-go 模型 id")
    models.set_defaults(func=_cmd_models)
