# 17 免订阅托管网关 ADR（#69 · #43 · 迭代 29）

> 适用版本：0.6 开发线（`0.6.0.dev0`）；版本状态见 [README](../README.md#版本状态)。

> 决策票（迭代 29）：大众产品用户没有供应商订阅、也不应接触供应商 key（#69）；同时给服务化（#43）
> 一个最小可跑原型。本轮只交付本 ADR 与 `examples/managed_gateway/` 可运行示例，
> **不改核心运行行为与公共 API**，不新增运行时依赖。

## 1. 背景

- **大众产品受众**：目标用户没有自己的 LLM 供应商订阅，也不应该被要求申请、粘贴或保管 API key（#69）。
- 现有 `OpenAICompatLLM` / `AnthropicLLM` / `subscription.OpenCodeServerLLM` 都假设**运行环境持有凭据**；
  把供应商 key 或订阅登录态分发到 Web / 小程序 / 桌面 / 移动客户端不可接受（可被抓包、反编译、转卖）。
- **服务化（#43）** 需要明确服务端边界：用户拿什么访问、上游凭据放在哪里、后续租户 / 配额 / 审计接在哪。

## 2. 决策：产品网关（Product Gateway）

采用「产品网关」模式：

- 客户端继续使用现有 `openai-compatible` provider（`OpenAICompatLLM`），把 `base_url` 指向产品网关；
  `api_key` 填**产品 token**（由平台签发的网关访问凭据），**不是**上游供应商 key。
- 网关服务端持有供应商凭据：本原型仅支持上游 API key（`UPSTREAM_API_KEY`）；
  复用 `subscription.py` 的已登录 OpenCode server（`subscription.OpenCodeServerLLM`）
  作为上游属于后续设计（非本原型实现）。对客户端只暴露标准 OpenAI-compatible 子集
  （`POST /v1/chat/completions`）。
- 客户端**无供应商 key、无供应商订阅**；更换上游 / 模型只改网关配置，客户端无需发版。

### 拓扑

```text
+------------------------------+     Bearer <product token>      +------------------------------+     vendor credential       +----------------------+
| Client                       |  POST /v1/chat/completions ---> | Product Gateway (prototype)   |  (UPSTREAM_API_KEY only)  | Upstream LLM         |
| Web / MiniProgram / Desktop  |  <---- JSON completion --------  | auth + access log (implemented)| -----------------------> | OpenAI-compatible    |
| Mobile (OpenAICompatLLM)     |                                  | rate limit / audit / tenant   |  <------------------------  | (UPSTREAM_BASE_URL)  |
|                              |                                  | hooks: 后续设计，非本原型实现   |                             |                      |
+------------------------------+                                  +------------------------------+                             +----------------------+
```

- 原型已实现：Bearer 产品 token 鉴权、请求/响应限额、非流式转发、错误通用化与 key 脱敏、
  仅含方法 / 路径 / 状态码 / 耗时的访问日志。
- 原型仅支持 `UPSTREAM_BASE_URL` + 可选 `UPSTREAM_API_KEY`（可选 Bearer key）；rate limit、
  audit、tenant hooks 与 `subscription.OpenCodeServerLLM` 订阅上游均属**后续设计 / 非本原型实现**。
- 客户端 → 网关：`Authorization: Bearer <product token>`；网关不把这个 token 转发给上游。
- 网关 → 上游：`Authorization: Bearer <UPSTREAM_API_KEY>`（若配置）；仅在服务端进程内可见。

## 3. 信任边界

| 项 | 位置 | 约束 |
|---|---|---|
| 供应商凭据（API key / 订阅登录态） | 仅服务端 env / secret | 不下发客户端；不进前端产物、日志、错误消息；诊断按 `redact_secrets` 口径脱敏 |
| 产品 token | 客户端 → 网关 `Authorization` | 与供应商 key 分离；可撤销 / 轮换 / 按租户签发（#44）；无法直接调用上游 |
| 请求 / 响应内容 | 客户端 ↔ 网关 ↔ 上游 | 网关访问日志只记方法 / 路径 / 状态码 / 耗时（启动行只报监听地址与模式），不记 header、token、key、body |
| 示例默认 token | 仅本地 mock 演示 | `demo-product-token` 仅在 mock 模式允许缺省；上游模式设置 `UPSTREAM_BASE_URL` 但缺少 `PRODUCT_TOKEN` 时**拒绝启动**（`ValueError` / 退出码非 0）；生产必须通过 `PRODUCT_TOKEN` 配置强 token（使用 demo token 时启动打印告警） |

网关实现约束：

- 鉴权先于请求体解析与上游调用（未授权请求不泄露校验细节、不消耗上游额度）；token 比较用常量时间比较。
- 上游响应只转发白名单响应头（当前仅 `Content-Type`，清洗并脱敏），不透传其它 header；仅处理非流式请求——
  `stream: true` 在 mock 与上游模式都明确返回 400 JSON 拒绝。
- 上游响应与错误处理：响应体里的供应商 key（原始与 JSON 转义形式）遮蔽为 `***`；上游错误响应返回**通用
  错误体**、不回显上游正文；上游响应有读取上限；**拒绝上游重定向**（避免把服务端凭据或请求体带到另一台
  主机）；网络/解析错误只返回通用 502，不回显异常原文、URL、header。
- 请求体有大小上限（超限 413）；非 POST 方法（含 `TRACE` 等未显式实现的方法）统一返回 405 JSON
  （`Allow: POST`）；不把原始异常 traceback 打给客户端。
- 框架侧（`store` / `artifacts` / `failure.json` / 观测钩子）继续遵守既有脱敏与「安全元数据」口径：
  凭据不进入线程状态、产物清单、诊断文件或观测字段。

## 4. 与框架的契合

| 部署模式 | 配置 | 说明 |
|---|---|---|
| 无 LLM | `provider=none`（别名 `disabled`） | 显式禁用；不要求 key、不联网 |
| 托管（推荐大众产品） | `provider=openai-compatible` + `base_url` 指向产品网关 | `api_key`=产品 token；供应商 key 仅服务端；**无需新增 core `managed` provider** |
| 本地模型 | `provider=openai-compatible` + 本地 Ollama / LM Studio / vLLM | 本地无订阅；同一 OpenAI-compatible 协议 |
| 订阅直连（服务端上游） | `subscription.OpenCodeServerLLM` | 后续设计（非本原型实现）；原型上游仅 `UPSTREAM_BASE_URL` + 可选 Bearer key |

结论：**不新增 `managed` provider**。现有 `OpenAICompatLLM` 的请求/响应契约就是网关客户端所需的最小协议；
核心只保持现有 transport、错误分类、重试、流式与脱敏能力，示例放在 `examples/managed_gateway/`，
零新运行时依赖（纯标准库网关）、零公共 API 变更。

## 5. 最小原型（本轮交付）

- `examples/managed_gateway/server.py`（stdlib only）：
  - `ThreadingHTTPServer`，默认 `127.0.0.1:8787`（`GATEWAY_PORT` 可改）；
  - `POST /v1/chat/completions`；`Authorization: Bearer <PRODUCT_TOKEN>` 鉴权（401）、坏 JSON（400）、
    未知路径（404）、非 POST 方法统一 405 JSON（含未显式实现的方法，`Allow: POST`）、请求过大（413）、
    `stream: true` 明确拒绝（400 JSON）；
  - 设置 `UPSTREAM_BASE_URL` 时用 `urllib` 转发（仅此一种上游；`UPSTREAM_API_KEY` 可选 Bearer key），
    `UPSTREAM_API_KEY` / `UPSTREAM_MODEL` 仅在服务端读取；只转发白名单响应头（`Content-Type`，
    清洗脱敏），响应体遮蔽 key 原始 / JSON 转义形式，上游错误只回通用错误体，拒绝重定向；
  - 未设置 `UPSTREAM_BASE_URL` 时为 mock 模式（`model=mock-gateway`），允许缺省 demo token，无 key 也能跑通；
    上游模式缺少 `PRODUCT_TOKEN` 时拒绝启动（`ValueError`，`main()` 非零退出）；
  - rate limit / audit / tenant hooks / 订阅上游为后续设计（非本原型实现）；
  - 访问日志仅 `method path status duration`（启动行只报监听地址与上游模式）。
- `examples/managed_gateway/client.py`：用框架 `OpenAICompatLLM` 指向网关，`api_key` 取 `PRODUCT_TOKEN`
  （产品 token），不读取任何供应商 key / 订阅配置。
- `examples/managed_gateway/README.md`：运行步骤、mock 模式、真实上游 env、安全边界。
- `tests/test_managed_gateway.py`：stdlib 本地临时端口 + 假上游，覆盖鉴权、转发、脱敏、白名单响应头、
  重定向拒绝、限额、状态码 / 未知方法、`stream: true` 拒绝与上游模式缺 token 拒绝启动。

**非目标（本轮不做）**：真实多租户隔离、配额 / 计费（#44 留后）、生产队列 / worker 池、TLS 终止与反代
（部署层）、流式网关完整适配（当前示例聚焦非流式 `complete`）。

## 6. 演进（#43 服务化）

| 阶段 | 形态 | 关键点 |
|---|---|---|
| P0（本轮） | 单进程 stdlib `ThreadingHTTPServer` | 本地演示与契约验证；无持久化；仅线程级并发 |
| P1 | 线程 / 异步 worker 池 + 有界队列 | 并发与排队上限；超限 429；连接/请求体/响应体上限；上游超时预算 |
| P2 | 外部队列 / 幂等 / 恢复 | 请求幂等键；失败可追踪；流式输出遵循首块后不重试；审计与计量入库 |

与现有 `store` 锁语义的衔接点：

- 网关请求处理本身**不写框架线程状态**；若把审计 / 请求日志 / 租户数据落到 `store`，按线程目录 +
  跨进程锁（`thread_lock`）语义挂载，遵守 `safe_path` / `thread_id` 规则。
- **不在网络 handler 内长时间持锁**：入队 / 落盘只做短临界区，上游调用在锁外完成；锁超时与和重试预算
  不混用。
- 多租户 home 隔离（#44）复用同一套 store 规则：每租户独立 home / 线程目录，不共享可写 store。
- 订阅直连上游（`subscription.py` / OpenCode server）的登录态与并发由服务端统一管理，客户端不可见。

## 7. #44 预留（不在本轮）

- **租户身份**：产品 token → 租户 / 用户 / 会话映射；签发、撤销、轮换与过期。
- **配额 / 计费**：按请求数 / token 用量限额，超额 429；透传 `usage` 供计量。
- **home 隔离**：每租户独立 home、线程目录与产物目录；跨租户不可见。
- **审计**：谁在何时调用了哪个模型、状态码、用量；只存安全元数据，不存 prompt 原文或凭据。

## 8. 验收与后续

本轮验收：

- [x] ADR（本文件）与文档索引 / README / MIGRATION 小补。
- [x] `examples/managed_gateway/server.py` 可独立用标准库运行（`python examples/managed_gateway/server.py`）。
- [x] `examples/managed_gateway/client.py` 用现有 `OpenAICompatLLM` 走通 mock 模式；
      客户端仅持产品 token，无供应商 key / 订阅。
- [x] 鉴权 / 错误码 / 日志字段 / 上游转发与脱敏行为满足第 5 节；`tests/test_managed_gateway.py`
      自动化覆盖安全边界（错误 token 不触发上游、产品 token 不转发、key 脱敏、重定向拒绝、
      请求/响应限额、白名单响应头、`stream: true` 拒绝、未知方法 405、上游模式缺 token 拒绝启动）。
- [x] `python -m py_compile`、`python -m ruff check .`、`PYTHONPATH=src python -m pytest -q` 通过。

后续：

1. #44：多租户、配额、计费、home 隔离、审计。
2. #43：worker 池 / 外部队列 / 幂等 / 恢复；部署层反代与 TLS。
3. 上游适配器统一：OpenAI-compatible、`subscription.py` 订阅直连、Anthropic 等收敛到网关上游接口。
