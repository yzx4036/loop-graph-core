# 测试矩阵（迭代 36 / #73）

> 范围：本仓 `loop-graph-core`。证据以命令与测试文件为准；本表不声称覆盖所有未列场景。
> 最近一次全量读数（2026-12-26，本地）：`1342 passed, 34 skipped`。

## 门禁命令

```bash
python -m ruff check .
python -m mypy src
python scripts/check-compatibility.py
python scripts/check-demo-sync.py
$env:PYTHONPATH='src'; python -m pytest -q
```

## 模块矩阵

| 模块/面 | 关键场景 | 主要测试/门禁 |
|---|---|---|
| graph/spec/state/minigraph/langgraph/dag/parallel | 构图、校验、合并/reducer、DAG、BSP 并行、双引擎 parity、回归 | `tests/test_state.py` `tests/test_dag.py` `tests/test_graph_parallel.py` `tests/test_graph_langgraph.py` `tests/test_*parity*` |
| store/session/gate/artifacts | 原子写/锁、快照/回滚、恢复、tenant 隔离、schema 信封兼容、门禁 | `tests/test_store*.py` `tests/test_session.py` `tests/test_tenant_isolation.py` `tests/test_persistence_schema.py` |
| llm/provider/subscription | none/mock/openai/anthropic、错误分类、流式、provider 登录、订阅/网关 | `tests/test_llm_transport.py` `tests/test_provider_login.py` `tests/test_subscription.py` `tests/test_managed_gateway.py` |
| plugins（核心+CLI+热插拔+通用 loader/声明式） | 声明/校验、allowlist/hash/pinned bytes、reload/disable 代际、跨进程锁、CLI JSON/错误码、loader 注册表与格式检测、声明式四 kind、allowlist 旧格式/显式 format、自定义 loader | `tests/test_plugins_core.py` `tests/test_plugins_cli.py` `tests/test_plugins_declarative.py`；总剧本 `tests/test_full_demo.py::test_plugin_generic_demo_end_to_end`（`python -m full_demo plugin generic-demo`，D16 area `plugins-general`） |
| toolkit/debug/context/monitor/config/decision/observability | 补丁/进程/仓库、DAP/CDP、检索、采样、配置、决策、观测 | `tests/test_toolkit_*.py` `tests/test_dap.py` `tests/test_cdp.py` `tests/test_context.py` `tests/test_monitor.py` `tests/test_config.py` `tests/test_decision.py` |
| full_demo / examples / scripts | 端到端 CLI 剧本、插件/PPT demo、通用插件 demo、兼容基线、demo 同步 | `tests/test_full_demo.py` `tests/test_demo_sync.py` `scripts/check-compatibility.py` `scripts/check-demo-sync.py` |

## 重点回归/故障注入证据

- 持久化损坏/未知版本/崩溃窗口/幂等重放：`tests/test_persistence_schema.py`、`scripts/drill_side_effects.py`
- 插件热插拔与并发：`tests/test_plugins_core.py`（reload/disable/SUPERSEDED/旧图保留/跨进程锁）
- 网关安全边界：`tests/test_managed_gateway.py`（token 不转发、脱敏、限额、错误码）
- 门禁防漂移：`tests/test_demo_sync.py`、`tests/test_compatibility_gate.py`

## 已知环境说明

- 本机无系统 `patch` 命令时，依赖系统 patch 的用例会失败/跳过；CI/具备 patch 的环境应全绿。
- macOS runner 可能因容量取消（非代码失败），以非取消 job 结果与本地门禁为准。
