# full_demo（完整示例 CLI）

`loop-graph-core` 的可运行示例 CLI（独立发行 `loop-graph-full-demo`，仅仓库内安装，不发布 PyPI）。
分组子命令演示框架的 session / graph / store / dag / review / agent / debug / context / monitor /
llm / patch / artifacts / provider / subscription / tenant 能力，并提供一个总剧本 `demo`。

## 安装与运行

```bash
# 仓库根目录；已执行 pip install -e ".[dev]" 时推荐一并安装示例
pip install -e ./examples/full_demo
python -m full_demo --help
python -m full_demo --home /tmp/lgc session run --thread-id demo-1 --seed 42
python -m full_demo demo        # 总剧本：串起全部已实现子命令（缺省用临时 home）
```

未安装示例包时，从仓库根可直接用 `PYTHONPATH=src:examples python -m full_demo ...`
（Windows：`$env:PYTHONPATH = "src;examples"`）；`tests/conftest.py` 也会自动加入这两个路径。

## LLM 三种部署模式

| 模式 | 配置 | 行为 | 演示命令 |
|---|---|---|---|
| 显式禁用（`none`） | `LOOP_LLM_PROVIDER=none`（别名 `disabled`） | 返回 `DisabledChatLLM` / `DisabledLLM`，任何调用立即抛 `ProviderNotImplementedError`（说明「本部署未启用 LLM（显式禁用）」），**不伪装 mock**、不需要 API key | `python -m full_demo llm none` |
| 本地模型 | `LOOP_LLM_PROVIDER=openai-compatible` + `LOOP_LLM_BASE_URL=http://127.0.0.1:11434/v1` + `LOOP_LLM_MODEL=...`（指向 Ollama / LM Studio / vLLM，本地无订阅） | `OpenAICompatLLM` 经 `StructuredChatAdapter` 适配为结构化协议 | `python -m full_demo llm stream`（离线 fake SSE） |
| 自有网关 | `LOOP_LLM_PROVIDER=openai-compatible` + `LOOP_LLM_BASE_URL=<网关>/v1` + `LOOP_LLM_API_KEY=<产品 token>` | 供应商 key 只留在网关服务端，客户端只持产品 token | 见下方 `examples/managed_gateway/` |

`llm mock` 是离线夹具演示（`MockChatLLM`），与 `none` 的区别：mock 返回预置结果，`none` 拒绝调用。

## managed gateway 示例

位置：[`examples/managed_gateway/`](../managed_gateway/)，完整说明见
[`examples/managed_gateway/README.md`](../managed_gateway/README.md)（ADR：
[`docs/design/17-managed-gateway-adr.md`](../../docs/design/17-managed-gateway-adr.md)）。

```powershell
# 终端 1：启动本地网关（未设 UPSTREAM_BASE_URL 时为 mock 模式）
$env:PYTHONPATH = "src"
python examples/managed_gateway/server.py
# 终端 2：客户端用 OpenAICompatLLM 指向网关，api_key = 产品 token
$env:PYTHONPATH = "src"
python examples/managed_gateway/client.py
```

接真实上游时只在**服务端**设置 `UPSTREAM_BASE_URL` / `UPSTREAM_API_KEY` / `UPSTREAM_MODEL`，
客户端始终只持有 `PRODUCT_TOKEN`；详见网关 README。

## 多租户隔离演示

`tenant demo` 用框架导出的 `tenant_app_dir` / `validate_tenant_id` 演示两个租户：

```bash
python -m full_demo --home /tmp/lgc-tenant tenant demo
```

输出包含：两个租户各自的 app_dir（`.full-demo/tenants/tenant-a` / `tenant-b`）、同名 thread_id
的线程目录不同且互不嵌套、写入 `tenant-a` 后 `tenant-b` 不可见（`isolated_before_write=true`）、
两个租户各自只读回自己写入的 owner，以及非法租户名 `../escape` 被 `TenantIdError` 拒绝。
完整语义见 [`docs/design/18-multi-tenant-adr.md`](../../docs/design/18-multi-tenant-adr.md)。

## 测试

```bash
python -m pytest tests/test_full_demo.py -q   # 仓库根直接跑：conftest 自动发现 src/ 与 examples/
python -m pytest -q                           # 默认全量回归
```

若在隔离环境里 `full_demo` 不可发现，`tests/test_full_demo.py` 会带清晰原因整体 skip；
不要依赖这个 skip，仓库内与 CI/release 均应真正执行（CI 安装 `pip install -e ".[dev]" -e ./examples/full_demo`）。
