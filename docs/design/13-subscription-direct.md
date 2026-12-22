# 13 OpenCode 订阅直连（#30 · 迭代 16）
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 目标：下游在 OpenCode 已登录的前提下，**不导出 key** 直接使用订阅跑 LLM。
> 实现框架 `ChatLLM` 协议（`complete(system, user, *, json_mode=False) -> str`）。
> v0.3.3 发布列车。

## 事实基线（2026-12-20 本机实测）

- `opencode auth list`：`OpenCode Go ... stored`；`opencode models` 有 `opencode-go/<model>`。
- server HTTP API（OpenAPI 3.1）：
  - `POST /api/experimental/generate/text`，body `{prompt: string, model?: Model.Ref | null}`
    → `{"data": {"text": string}}`；描述：「Run one stateless model generation using the server's base configuration」。
  - `Model.Ref` = `{"id": string, "providerID": string, "variant"?: string}`。
  - `GET /api/model`、`GET /api/model/default`、`GET /api/provider`、`GET /api/integration`。
  - 该端点 `security: []`（本地免鉴权；server 另有 pairing 机制）。
- 官方 SDK 只有 TypeScript（`@opencode/sdk` / `@opencode/client`）；Python 无官方 SDK。

## 模块 `subscription.py`

```python
@dataclass(frozen=True)
class ModelRef:
    provider_id: str
    model_id: str
    variant: str | None = None
    @classmethod
    def parse(cls, text: str) -> ModelRef        # "provider/id[#variant]"
    def to_payload(self) -> dict[str, str]        # {"providerID","id","variant"?}

class OpenCodeServerLLM:
    """ChatLLM 实现：登录验证 → 本地 server 生成端点 → 文本。"""
    def __init__(self, *, base_url: str | None = None,
                 model: str | ModelRef | None = None,
                 timeout: float = 60.0,
                 headers: Mapping[str, str] | None = None,
                 env: Mapping[str, str] | None = None,
                 login_provider: str | None = "opencode-go",
                 backends: Sequence[LoginBackend] | None = None,
                 transport: Callable[[str, bytes], bytes] | None = None)  # 测试注入
    def complete(self, system: str, user: str, *, json_mode: bool = False) -> str
```

### 环境变量（前缀参数化，沿用框架惯例）

| 变量 | 缺省 | 作用 |
|---|---|---|
| `LOOP_OPENCODE_SERVER_URL` | — | HTTP 直连 base_url（如 `http://127.0.0.1:4096`） |
| `LOOP_OPENCODE_MODEL` | server 默认 | 模型 ref：`provider/model[#variant]` |
| `LOOP_OPENCODE_TIMEOUT` | `60` | 请求超时（秒） |
| `OPENCODE_BIN` | `opencode` | CLI 兜底时的命令前缀（复用 provider_login 的解析语义） |

### 通道选择（有序）

1. `base_url`（参数 > 环境变量）→ `POST {base}/api/experimental/generate/text`（标准库 `urllib`）。
2. 否则 CLI 兜底：`<opencode-bin> api post /api/experimental/generate/text --data <json>`
   （借用 `opencode api` 的 service 发现与认证，零 Python 侧依赖）。

### 登录门槛

- `complete` 第一步：`require_provider_login(login_provider, env, backends=...)`。
- 未登录/CLI 不可用 → 抛 `ProviderLoginError`，**不得发起任何生成请求**：
  HTTP 通道对生成端点零请求；CLI 兜底不得启动 `opencode api` 子进程。
  （登录探测自身会跑 `opencode auth list`——这是唯一不读凭据的状态来源，允许。）
- `login_provider=None` 表示显式跳过（高级用法，文档注明风险）。

### 错误模型（复用 `llm.py`）

| 情形 | 异常 |
|---|---|
| 连接失败 / 超时 / 5xx / 502 / 503 | `LLMTransientError` |
| 404（端点不存在）/ 400 / 401 / 422 | `LLMPermanentError`（消息含「server 可能是旧版本」的版本护栏提示） |
| 响应不是 `{data:{text}}` | `LLMResponseError`（响应经 `redact_secrets` 限长后展示） |

### 语义

- `model` 为 None 时不传该字段（用 server 默认模型）。
- `json_mode=True`：生成端点无 JSON 模式，在 prompt 末尾附「只输出 JSON」。
- prompt = `system + "\n\n" + user`（framework 惯例）。
- 响应文本原样返回；不做二次解析。

## 测试矩阵（`tests/test_subscription.py`）

| 用例 | 判据 |
|---|---|
| fake HTTP server 正常返回 | 请求 JSON 含 prompt 与 model ref；返回文本正确 |
| 未登录（fake backend）| 抛 ProviderLoginError；生成端点零请求、无 `opencode api` 子进程（登录探测本身允许）|
| 端点 404 / 400 | LLMPermanentError，含版本护栏提示 |
| 500 / 超时 | LLMTransientError |
| 非 JSON / 缺 data.text | LLMResponseError，原文限长脱敏 |
| json_mode | prompt 末尾含「只输出 JSON」 |
| ModelRef.parse | 正常 / 带 variant / 非法格式报错 |
| CLI 兜底 | fake opencode 脚本写出响应 JSON，被正确解析 |
| 不读凭据 | 守卫测试（open/io.open/pathlib）|
| 真实 server 集成 | 仅当 `LOOP_OPENCODE_SERVER_URL` 设置且登录可用时跑，否则 skip |

## 非目标

- 不实现登录本身（OpenCode 负责）；不导出 / 缓存 / 打印凭据。
- 不封装 OpenCode 的 agent 语义（只做无状态生成）。
- 不追 session 流式事件（`generate/text` 一次性返回；流式后续再议）。
