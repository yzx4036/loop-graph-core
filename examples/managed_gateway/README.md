# managed_gateway 示例（免订阅托管网关最小原型）

演示「产品网关」模式（ADR 见 [`docs/design/17-managed-gateway-adr.md`](../../docs/design/17-managed-gateway-adr.md)）：
**客户端不持有供应商 key / 订阅**，只持产品 token；供应商凭据只在网关服务端环境变量里。

- `server.py`：纯标准库（`ThreadingHTTPServer`）最小网关，OpenAI-compatible 子集 `POST /v1/chat/completions`。
- `client.py`：用框架现有 `OpenAICompatLLM` 指向网关，`api_key`=产品 token。

## 拓扑

```text
Client (Web / 小程序 / 桌面 / 移动)      Bearer <product token>      Product Gateway（原型：Bearer 鉴权 + 访问日志）
  OpenAICompatLLM  -------------------->  server.py  ----------------->  Upstream LLM（仅 UPSTREAM_BASE_URL + 可选 UPSTREAM_API_KEY）
                    <---- JSON ---------                <---- 转发 ----   （供应商 key 只在服务端；订阅上游为后续设计）
```

> 本原型**仅支持** `UPSTREAM_BASE_URL` + 可选 `UPSTREAM_API_KEY`（Bearer key）这一种上游；
> rate limit、audit、tenant hooks 与 `subscription.OpenCodeServerLLM` 订阅上游均属**后续设计 / 非本原型实现**
> （见 ADR 第 5 / 7 节）。

## 本地运行（无任何 key，mock 模式）

先启动网关（默认 `127.0.0.1:8787`，未设置 `UPSTREAM_BASE_URL` 时为 mock 模式）：

```powershell
# 仓库根目录；若未安装 editable 包，先设 PYTHONPATH=src 供 client 导入框架
$env:PYTHONPATH = "src"
python examples/managed_gateway/server.py
```

另开一个终端运行客户端：

```powershell
$env:PYTHONPATH = "src"
python examples/managed_gateway/client.py
```

预期：客户端打印类似
`managed-gateway mock response: request accepted; no upstream configured (provider key never leaves the server)`。
mock 响应固定 `model=mock-gateway`，不需要任何供应商 key 或订阅。

可选环境变量：

| 变量 | 端 | 缺省 | 说明 |
|---|---|---|---|
| `GATEWAY_PORT` | server / client | `8787` | 监听 / 连接端口 |
| `PRODUCT_TOKEN` | server / client | `demo-product-token`（仅 mock 模式） | 产品 token（两端一致）。缺省 demo token 仅允许 mock 本地演示；设置 `UPSTREAM_BASE_URL` 时**必需**，缺失则拒绝启动；生产必须配置强 token |
| `GATEWAY_MODEL` | client | `mock-gateway` | 客户端请求体里的 `model`（服务端可被 `UPSTREAM_MODEL` 覆盖） |

未设置 `PRODUCT_TOKEN` 时：mock 模式会打印告警（`demo-product-token` 仅作本地演示）；
上游模式（设置了 `UPSTREAM_BASE_URL`）直接拒绝启动并非零退出，避免带着公开默认 token 暴露上游。

## 接真实上游（供应商 key 只在服务端）

在**服务端**环境变量里配置（客户端不需要这些；本原型上游仅支持 `UPSTREAM_BASE_URL` + 可选 Bearer `UPSTREAM_API_KEY`，订阅上游/限流/审计/租户钩子为后续设计）：

| 变量 | 必需 | 说明 |
|---|---|---|
| `UPSTREAM_BASE_URL` | 是 | 上游 OpenAI-compatible base_url，如 `https://api.openai.com/v1` 或本机 Ollama `http://127.0.0.1:11434/v1`。网关转发到 `{UPSTREAM_BASE_URL}/chat/completions` |
| `UPSTREAM_API_KEY` | 视上游 | 供应商 key；仅网关发往上游，不下发客户端、不写日志、转发响应里若回显会被遮蔽 |
| `UPSTREAM_MODEL` | 否 | 转发时强制覆盖请求体里的 `model` |

```powershell
$env:UPSTREAM_BASE_URL = "https://api.openai.com/v1"
$env:UPSTREAM_API_KEY  = "<供应商 key，仅服务端>"
$env:UPSTREAM_MODEL    = "gpt-4o-mini"
$env:PRODUCT_TOKEN     = "<签发给客户端的产品 token>"
python examples/managed_gateway/server.py
```

客户端仍然只设置产品 token（与 server 一致）：

```powershell
$env:PRODUCT_TOKEN = "<同一个产品 token>"
$env:GATEWAY_MODEL = "mock-gateway"   # 若服务端设置了 UPSTREAM_MODEL 则可忽略
python examples/managed_gateway/client.py
```

## 行为与安全边界

- **鉴权**：除 `POST /v1/chat/completions` 外的路径返回 404；非 POST 方法（含 `GET` / `OPTIONS` /
  `TRACE` 等未显式实现的方法）统一返回 405 JSON（`Allow: POST`）；缺少或错误
  `Authorization: Bearer <PRODUCT_TOKEN>` 返回 401；坏 JSON / 缺 `messages` 返回 400；请求体超过
  1 MiB 返回 413。鉴权先于请求体解析与上游调用。
- **仅非流式**：`stream: true` 在 mock 与上游模式下都返回 400 JSON 拒绝（本原型不做流式转发）。
- **凭据分离**：客户端的 `api_key` 是产品 token；服务端用 `UPSTREAM_API_KEY` 替换 `Authorization`
  发往上游，**产品 token 不转发给上游**（未配置 `UPSTREAM_API_KEY` 时不带 `Authorization`）。
- **脱敏与响应头白名单**：上游响应体里供应商 key 的原始与 JSON 转义形式都会被替换为 `***`；只回传
  白名单响应头（`Content-Type`，清洗并脱敏），不原样透传上游其它 header。
- **上游安全**：拒绝上游 HTTP 重定向（避免把凭据带到其他主机）；上游响应有 16 MiB 读取上限；
  上游错误响应只返回通用错误体（保留状态码，不回显上游正文）；网络 / 解析错误只返回通用 502，
  不回显异常原文、URL 或 header。
- **请求日志**：只输出时间戳 + 方法 + 路径 + 状态码 + 耗时（到 stderr），不打印 token、key、header 或 body；
  启动行只报告监听地址与上游模式（mock / upstream），默认 token 告警不打印 token 值。
- **非目标**：限流（rate limit）、审计（audit）、租户钩子（tenant hooks）、`subscription.OpenCodeServerLLM`
  订阅上游均为**后续设计 / 非本原型实现**；也不做真实多租户隔离、配额 / 计费（#44 留后）、生产队列 /
  worker 池或 TLS 终止（由部署层反代承担）；当前只演示非流式 `complete`。

> 该示例为本地原型：默认只绑定 `127.0.0.1`。暴露到公网前必须补上 TLS、强产品 token 管理、
> 限流与租户隔离（见 ADR 第 6 / 7 节）。
