**verdict: adjust**

**findings**

1. **P1 — 生产配置可带着公开默认 token 启动**  
   **file:line:** `examples/managed_gateway/server.py:76,423-429`  
   **问题：** 缺少 `PRODUCT_TOKEN` 时，网关仍接受公开的 `demo-product-token`；启动只打印告警。若上游已配置、服务又经反向代理对外开放，任何人都能用已知 token 调用上游。  
   **证据：** `from_env()` 回退到 `DEMO_PRODUCT_TOKEN`，`main()` 告警后继续 `serve_forever()`。  
   **建议修法：** 上游模式下缺少 `PRODUCT_TOKEN` 就拒绝启动；本地 mock 演示如需默认 token，应要求显式启用 demo 模式。  
   **验证方式：** 覆盖“上游已配置但 token 缺失”时启动失败，以及显式本地 mock 模式仍能启动。

2. **P1 — 网关安全边界没有自动化覆盖**  
   **file:line:** `docs/design/17-managed-gateway-adr.md:120-121`  
   **问题：** ADR 勾选了鉴权、限额、转发和脱敏验收，但提交没有新增网关测试；现有 LLM transport 测试不验证这个 server 的行为。  
   **证据：** diff 新增的文件只有文档和示例；没有 `tests/test_managed_gateway.py`。  
   **建议修法：** 添加本地临时端口测试，并用假的上游 HTTP 服务覆盖错误 token 不触发上游、产品 token 不转发、key 脱敏、拒绝重定向、请求/响应限额、状态码和 mock/真实转发。  
   **验证方式：** 自动测试断言上游收到的 Authorization 仅为供应商凭据，目标服务器未收到重定向请求，日志和返回体均无 key。

3. **P2 — 响应脱敏只替换正文中的原始字节**  
   **file:line:** `examples/managed_gateway/server.py:116-123,317,322`  
   **问题：** `_redact_bytes()` 只替换正文里与 key 完全相同的 UTF-8 字节；JSON 转义后的 key 不会命中。上游的 `Content-Type` 又被原样传给客户端，未做脱敏。  
   **证据：** 正文只经过 `payload.replace(needle, b"***")`；响应头直接取上游的 `Content-Type`。  
   **建议修法：** 只转发允许的响应头；对 JSON 错误响应解析后递归遮蔽，或对上游错误一律返回通用错误体。明确文档承诺的脱敏范围。  
   **验证方式：** 上游分别返回原样 key、JSON 转义 key，以及包含 key 的 `Content-Type`；断言客户端响应不含 key。

4. **P2 — `stream: true` 在 mock 和真实上游模式下语义不同**  
   **file:line:** `examples/managed_gateway/server.py:281-290,292-338`  
   **问题：** mock 模式忽略 `stream` 并返回普通 JSON；真实上游模式会转发 `stream: true`，但先把 SSE 全部读完再发送，无法提供实时流式响应。ADR 明确本轮聚焦非流式。  
   **证据：** handler 未检查 `body["stream"]`；代理使用 `_read_bounded()` 读完整响应后才 `_send_raw()`。  
   **建议修法：** 本轮拒绝 `stream: true` 并返回明确状态码；或者实现真正的流式转发及对应限额和断连处理。  
   **验证方式：** 对 mock 与假上游分别发送 `stream: true`，断言两者一致拒绝；若实现流式，则验证首块到达无需等待上游结束。

5. **P2 — 未显式实现的方法不会返回文档所称的 405**  
   **file:line:** `examples/managed_gateway/server.py:185-204`；`examples/managed_gateway/README.md:76-78`  
   **问题：** 只覆盖列出的几种 `do_*` 方法。像 `TRACE` 这样的其他合法方法会落到 `BaseHTTPRequestHandler` 默认处理并返回 501，而 README 声称错误方法返回 405。  
   **证据：** handler 没有统一处理未知方法；README 对错误方法作了无条件的 405 声明。  
   **建议修法：** 统一把该端点的非 POST 方法映射到 405，并保持 JSON 错误格式；或缩小文档声明范围。  
   **验证方式：** 对 `GET`、`OPTIONS`、`TRACE` 等方法做 HTTP 集成断言，状态码和响应格式一致。

6. **P2 — 架构图把尚未实现的能力画成当前网关功能**  
   **file:line:** `docs/design/17-managed-gateway-adr.md:31-33,65`；`examples/managed_gateway/README.md:12`  
   **问题：** 图中标有 rate limit、audit、tenant hooks；示例代码只有 Bearer 鉴权和基本 stderr 访问日志，也没有租户逻辑。ADR 还把 `subscription.OpenCodeServerLLM` 描述为网关上游实现，但示例没有接入该适配器。  
   **证据：** server 仅实现请求转发和访问日志；ADR 后文又把配额、租户和审计列作后续工作。README 的非目标也要求公网前补限流与隔离。  
   **建议修法：** 在图中标明限流、审计、租户和订阅上游属于后续设计；明确本原型只支持 `UPSTREAM_BASE_URL` 加可选 Bearer key。  
   **验证方式：** 对照 ADR、示例 README 和代码逐项核验功能标签，不再把未实现能力表述为现状。

客户端确实只持有产品 token，代理也没有把入站 Authorization 转发给上游；重定向被拒绝，常见错误路径不会回显原始异常。文档没有声称 core 新增了 managed provider，使用的是既有 `OpenAICompatLLM`；主要需要修正安全默认值、边界覆盖和原型能力描述。

**summary:** 核心凭据分离与重定向边界方向正确，但默认公开 token、未覆盖的安全测试及数处原型语义/文档差异需要调整后再通过。