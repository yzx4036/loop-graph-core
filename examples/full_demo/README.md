# full_demo（完整示例 CLI）

`loop-graph-core` 的可运行示例 CLI（独立发行 `loop-graph-full-demo`，仅仓库内安装，不发布 PyPI）。
分组子命令演示框架的 session / graph / store / dag / review / agent / debug / context / monitor /
llm / patch / artifacts / provider / subscription / tenant / plugin 能力，并提供一个总剧本 `demo`。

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

## 插件热插拔演示

`plugin demo` 演示最小单文件插件 + 热插拔 + 停用（临时 home 内自包含，不触网）：

```bash
python -m full_demo plugin demo
```

流程：写入 `plugin.py`（节点类型 `demo_echo`，输出 `text + ":v1"`）→ `PluginManager(home).enable`
→ `compose_registry → build_graph → compile_graph → invoke` 得到 `hi:v1`；改写插件为 `:v2` 后
未 refresh 的 `reload` 被 pinned 哈希门禁拒绝（`PluginIntegrityError`/`INTEGRITY`）；再用第二个
`PluginManager(home)` 只刷新磁盘 allowlist 的 pinned 哈希（`enable(refresh=True)`），此时演示
manager 的新构图仍输出 `hi:v1`；随后演示 manager 自己调用 `reload()` 才切换到 v2 代际：旧已
编译图仍输出 `hi:v1`，新构图输出 `hi:v2`；`disable` 后旧图仍可用，新构图 `resolve` 抛
`PluginDisabledError`（`DISABLED`）。输出含 `v1_output` / `before_reload_output` /
`after_reload_output` / `old_graph_preserved` / `reload.integrity_gate` /
`disabled.new_compose_error_code` 等读数。


## 插件定制任务编排示例（PPT）

`ppt demo` 展示如何用插件把“任务编排”做成可热插拔节点：注册 `ppt_outline / ppt_slides / ppt_export` 三个节点，用 DAG 编排 `outline -> slides -> export`，输出结构化 JSON 与可读 Markdown 幻灯片产物。

```bash
python -m full_demo ppt demo
# 可选：指定产物输出目录（插件仍写在 --home 下）
python -m full_demo --home /tmp/lgc-ppt ppt demo --out /tmp/lgc-ppt/out
```

流程：写入单文件 `ppt_plugin.py`（`@plugin_node("ppt_outline")` / `ppt_slides` / `ppt_export`），
`PluginManager(home).enable(...)` 后 `compose_registry() -> build_graph() -> compile_graph() -> invoke()` 得到 v1 产物；
再改写插件主题策略（如 `blue-v1` -> `sunset-v2`），用第二个 manager `enable(..., refresh=True)` 刷新 allowlist pinned hash，
由原 manager `reload()` 热插拔。断言：旧已编译图仍产出 v1，新构图产出 v2（`old_graph_preserved=true`，`hotplug_ok=true`）。

按同样方式定制自己的任务编排插件：

1. 定义节点函数并用 `@plugin_node("your_type")` 注册（从 `node.params` 读取可配置参数，如主题/输出名）。
2. 写一个 DAG（`DagSpec.from_dict`）把节点按依赖连成 `entry -> ... -> terminal`。
3. `PluginManager(home).enable(name, plugin_dir)` 加载插件，`compose_registry()` 作为注册表传给 `build_graph()`。
4. `compile_graph(...).invoke(initial_state)` 执行；需要热更新时改写插件后 `enable(..., refresh=True)` + `manager.reload(name)`，旧已编译图保持旧行为。

## demo 同步规则（D16）

修改或新增框架公开能力必须同步更新本示例（或对应 demo）与测试，并在
[`DEMO_COVERAGE.json`](DEMO_COVERAGE.json) 登记覆盖映射；`python scripts/check-demo-sync.py` 门禁
校验 `src/loop_graph_core` 全部公开模块、demo 命令目标与测试文件是否齐全（CI `lint` 与发布
`verify` 均执行）。**该规则仅约束本框架仓 `loop-graph-core`**；下游业务仓或独立新工程按需自行决定，
不受本门禁约束。

## 测试

```bash
python -m pytest tests/test_full_demo.py -q   # 仓库根直接跑：conftest 自动发现 src/ 与 examples/
python -m pytest -q                           # 默认全量回归
```

若在隔离环境里 `full_demo` 不可发现，`tests/test_full_demo.py` 会带清晰原因整体 skip；
不要依赖这个 skip，仓库内与 CI/release 均应真正执行（CI 安装 `pip install -e ".[dev]" -e ./examples/full_demo`）。
