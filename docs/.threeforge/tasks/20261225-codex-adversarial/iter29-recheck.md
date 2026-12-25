**verdict: adjust（暂不通过）**

**findings**

1. **P1 — 上游模式仍可用公开 demo token 启动。** 缺少或空白的 `PRODUCT_TOKEN` 经 `from_env()` 会拒绝启动，`main()` 也会返回非零；但显式设置 `PRODUCT_TOKEN=demo-product-token` 会通过检查，只打印告警后继续。直接构造 `GatewayConfig(upstream_base_url=...)` 也会采用 dataclass 的 demo token 默认值。若网关对外暴露，公开 token 就能通过鉴权。[server.py](E:/_Proj/LangGraphProj/loop-graph-core/examples/managed_gateway/server.py:69) [server.py](E:/_Proj/LangGraphProj/loop-graph-core/examples/managed_gateway/server.py:95) [server.py](E:/_Proj/LangGraphProj/loop-graph-core/examples/managed_gateway/server.py:543)  
   建议在配置创建或服务启动时拒绝“上游模式 + demo token”，并补上显式 demo 值和直接构造配置的测试。现有测试只覆盖缺失、空白 token。[test_managed_gateway.py](E:/_Proj/LangGraphProj/loop-graph-core/tests/test_managed_gateway.py:153)

2. **P2 — 非规范但有效的 JSON 转义仍会泄漏上游 key。** 脱敏只替换原始 key 和 `json.dumps()` 生成的标准转义形式。比如 key 为 `vendor-key`，响应正文写成 `{"key":"\u0076endor-key"}` 时，字节替换不会命中，JSON 解码后仍是原 key。我用纯内存调用确认了这一点。当前测试覆盖的是标准 `json.dumps()` 转义形式，未覆盖这种有效替代写法。[server.py](E:/_Proj/LangGraphProj/loop-graph-core/examples/managed_gateway/server.py:136) [server.py](E:/_Proj/LangGraphProj/loop-graph-core/examples/managed_gateway/server.py:152) [test_managed_gateway.py](E:/_Proj/LangGraphProj/loop-graph-core/tests/test_managed_gateway.py:241)  
   建议对 JSON 响应解析后脱敏字符串值并重新序列化，或收窄文档中的脱敏承诺；同时加入该用例。

3. **P3 — MIGRATION 仍有一处未标注的订阅上游能力。** [MIGRATION.md](E:/_Proj/LangGraphProj/loop-graph-core/docs/MIGRATION.md:645) 写着服务端网关持有 `UPSTREAM_API_KEY`“或订阅登录态”，没有说明订阅上游是后续设计。示例 README 和 ADR 已明确标为未实现，建议把这处也改成一致的能力描述。[托管网关 README](E:/_Proj/LangGraphProj/loop-graph-core/examples/managed_gateway/README.md:17) [ADR](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/17-managed-gateway-adr.md:41)

**summary**

其余目标均有代码和测试覆盖：缺 token 启动失败、错误 token 不触发上游、产品 token 不转发、响应头白名单、上游错误通用化、重定向拒绝、请求与响应限额、mock 和上游模式拒绝 `stream: true`，以及 `GET`、`OPTIONS`、`TRACE` 返回带 `Allow: POST` 的 405。README 和 ADR 对限流、审计、租户钩子及订阅上游的后续能力标注清楚。访问日志当前只输出方法、去掉 query 的路径、状态和耗时，但测试未断言日志不会包含凭据。

我尝试运行 `tests/test_managed_gateway.py`：两项配置测试通过，其余 13 项在本机回环连接处被沙盒以 `WinError 10013` 拦截；沙盒外重跑审批请求未成功，因此这些动态用例无法在本环境确认，不能把该结果当作代码断言失败。HEAD 确认为 `2d670f2`。