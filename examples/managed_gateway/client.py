"""托管网关客户端示例：只持产品 token，不持供应商 key / 订阅。

使用框架现有 `OpenAICompatLLM`，把 `base_url` 指向自有网关（默认
`http://127.0.0.1:8787/v1`）；`api_key` 读取 `PRODUCT_TOKEN`，它是**产品 token**，
不是上游供应商 key。供应商凭据只在网关服务端环境变量里，客户端代码不读取、
不保存、不发送任何供应商 key 或订阅登录态。

运行（先启动 `examples/managed_gateway/server.py`）：
    python examples/managed_gateway/client.py
"""

from __future__ import annotations

import os
import sys

from loop_graph_core.llm import LLMError, OpenAICompatLLM

DEFAULT_PORT = 8787
DEFAULT_MODEL = "mock-gateway"
#: 仅用于本地演示；生产环境由平台签发产品 token 并通过 PRODUCT_TOKEN 注入。
DEFAULT_PRODUCT_TOKEN = "demo-product-token"


def main() -> int:
    raw_port = (os.environ.get("GATEWAY_PORT") or "").strip() or str(DEFAULT_PORT)
    try:
        port = int(raw_port)
    except ValueError:
        print(f"invalid GATEWAY_PORT: {raw_port!r}", file=sys.stderr)
        return 2
    if not 0 <= port <= 65535:
        print(f"GATEWAY_PORT out of range: {port}", file=sys.stderr)
        return 2

    # 客户端只拿产品 token（PRODUCT_TOKEN），没有供应商 key / 订阅配置。
    product_token = (os.environ.get("PRODUCT_TOKEN") or "").strip() or DEFAULT_PRODUCT_TOKEN
    model = (os.environ.get("GATEWAY_MODEL") or "").strip() or DEFAULT_MODEL

    chat = OpenAICompatLLM(
        base_url=f"http://127.0.0.1:{port}/v1",
        api_key=product_token,
        model=model,
        timeout=30.0,
        max_retries=1,
    )
    try:
        answer = chat.complete(
            "You are a concise assistant.",
            "Say hello from a client that holds only a product token, with no vendor API key or subscription.",
        )
    except LLMError as exc:
        print(f"request failed: {exc}", file=sys.stderr)
        return 1
    print(answer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
