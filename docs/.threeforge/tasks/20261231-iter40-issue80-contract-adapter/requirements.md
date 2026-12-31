# 迭代 40 应用后端对接契约 + 参考适配层（#80）

> 迭代：迭代 40（单票补强线） · 里程碑：#39「迭代 40: 应用后端对接契约 + 参考适配层」 · 开发线：0.11.0.dev0（基线：已发布 v0.10.0）
> 票：#80

## 背景

Web 工作台与应用后端服务的对接需要稳定契约。按 ADR 18「框架是库而不是服务」与 ADR 20 兼容契约，`loop-graph-core` 不在 `src/` 内提供 HTTP/gRPC 服务端，但应把已有 Python API / CLI / JSON 契约整理成面向应用后端（含其他技术栈）的对接面，并给出不进 core wheel 的最小参考适配层。

预研依据：2026-12-31 对 `nexu-io/opengame`（Apache-2.0，TypeScript，AI 游戏工作室产品）的采纳预研结论——两者不是同类、不是替代关系；只吸收 A 档机制与设计口径，不引入其运行时与代码。A1–A4 已同步写入 GitHub #80 正文。

## 基线事实（带 file:line）

- `docs/design/03-interfaces.md`：§1 Python API、§2 CLI 契约（stdout 单条 JSON、退出码 0/1）、§3 JSON 形状（`state.json` / `failure.json` / `gate.json` / `iterations/history.json` / `artifacts.json`）、§4 环境变量、§5 兼容策略；`tests/test_interfaces_doc.py` 锁定模块集合与 153 个导入数。
- `scripts/check-compatibility.py` + `docs/.compatibility/baseline-v0.7.0.json` / `baseline-v0.8.0.json` 锁住 Python 公开签名；`plugins/errors.py:20-33` 9 个插件错误码封闭；`src/loop_graph_core/cli.py:27,50,64` 固定 stdout 单 JSON 与 0/1 退出码。
- `session.py:501, 565-625`：`run_thread → awaiting_approval → resume_thread(approve/reject/recover)`；`interaction.py:16-24`：`Interaction` 协议（`ask`/`notice`）；`runtime.py:15-28`：`Runtime(home, clock, interaction, app_dir)`；`store.py:343-355, 688, 871`：`tenant_app_dir` / `thread_lock` / `safe_path`；锁序 `_plugin_lock -> allowlist_lock -> self._lock`（`plugins/manager.py:11-13, 305-363`）。
- `pyproject.toml` dev 依赖已含 `jsonschema==4.26.0`；core 零运行时依赖（可选 `langgraph` / `websocket-client`）；`examples/managed_gateway/server.py` 为 ADR 17 P0 stdlib 网关原型（仅 completion，无持久化/认证）。

## 范围

1. **应用后端对接契约**：在 `docs/design/03-interfaces.md` 新增「应用后端对接契约」章节（或独立契约文档并在 03 与 `docs/README.md` 挂链），覆盖 session 生命周期与人审决策迁移、只读面（`inspect_thread` / 快照 / 产物清单）、`Interaction`/`Runtime` 宿主责任、`thread_lock`/`safe_path`/`tenant_app_dir`/锁序/ADR 19 幂等与脱敏不变量、`watch` NDJSON 与结构化日志事件、插件 9 码与框架异常到 HTTP 状态建议映射。
2. **机器可读 JSON Schema + 一致性门禁**：覆盖上述落盘与交互形状，复用 `jsonschema` dev 依赖，以真实落盘 JSON 和 CLI `--json` 输出做正反例校验，防文档/Schema/实现漂移；只锁已稳定字段，新增一律 additive（ADR 20）。
3. **参考适配层**：新增 `examples/app_backend_adapter/`（不进 core wheel），零新增运行时依赖（优先 stdlib `ThreadingHTTPServer`，对齐 `examples/managed_gateway/server.py`），跑通 `run → awaiting_approval → approve/reject/recover → inspect` 闭环、SSE/NDJSON 事件、`Interaction` HTTP/队列承接、`tenant_app_dir` 隔离、统一 `{code,message,details}` 响应；附 smoke/一致性测试与 README（明确其他技术栈对接边界与「执行核仍在 Python」）。

## 可借鉴机制（OpenGame 预研 A 档，2026-12-31）

> 来源：`nexu-io/opengame` 的 `docs/agent-runtime-architecture.md`、`docs/capability-center.md`、`docs/mcp-phase1-tools.md`、`package.json` 与 `openmotion_game_validate/simulate/playtest`。**只吸收机制与设计口径，不引入其运行时、依赖或代码。**

| # | 借鉴项 | 落进 #80 的位置 | 边界 / 不采纳 |
|---|---|---|---|
| A1 | Control Plane / Compute Plane 分离（本地直连 / bridge / remote service 三层形态） | 契约明确应用后端（Control Plane：认证/租户/队列/审计/HTTP+SSE/记忆）↔ core + 下游核心（Compute Plane：图执行/state 真源/插件），并写清未来跨进程/远程协议口径 | #80 只定契约与本地参考适配，不实现 bridge / remote-agent；不改 core 真源与锁序（ADR 17 §6、ADR 18） |
| A2 | Unified Capability Center「单次声明、双通道」与不可变溯源 | 机器可读 JSON Schema 作为唯一真源，同时驱动契约文档、一致性正反例测试与参考适配层接口/错误形状；固定 `schema_version`、统一 `{code,message,details}` 与可追踪请求元信息 | 不引入 capability registry 运行时与三层热配置；Schema 按 ADR 20 只锁已稳定面、仅 additive |
| A3 | 多形态前端（Web / Desktop / Cloud）+ MCP-first 单一职责工具与 `requestId` 去重 | 契约不绑定特定 UI 形态；参考其工具命名与 `requestId` 幂等去重口径，落到参考适配层端点设计与幂等键要求 | 不把 MCP server / Node 工具链塞进 core；不复制任何模板/媒体资产 |
| A4 | 确定性 smoke / simulation 验收（固定输入 → 可判定状态读数） | 参考适配层 smoke / 契约一致性测试用固定输入 + fake clock + `NonInteractiveInteraction`，断言状态机读数与 9 错误码正反例，不依赖随机与真实外部模型 | 不替换本仓 pytest / D16 / 双基线门禁，仅补充参考适配层验收 |

**明确不吸收**：OpenGame 的 Node/pg/Redis/S3/Agent CLI 运行时、Agent harness 与 capability registry 实现、游戏模板与媒体资产、9 平台发布适配器；长期记忆仍按方案 A 在应用后端侧实现，不在 #80 冻结 `memory_provider` / `context_provider` 契约（ADR 21 §3.2「不预留占位参数」）。

## 非目标

- 不改 `src/loop_graph_core/**` 公开签名/默认行为/状态真源，不在 core 内提供 HTTP 服务或新增运行时依赖（ADR 18 / ADR 20）。
- 不新增插件错误码；不改 `examples/full_demo` 既有 70 步剧本与 `DEMO_COVERAGE.json` 既有 area（原则上不新增 `src` 公开模块）。
- 不冻结未定的 `memory_provider` / `context_provider` 契约；不做登录鉴权、生产队列/worker 池、TLS/反代、计费配额的完整实现（ADR 17 P1/P2、ADR 18 应用层职责）。

## 验收口径

- [ ] 契约章节完整、所有状态/字段/错误映射带 `file:line` 依据；
- [ ] 机器可读 JSON Schema 覆盖落盘与交互形状，一致性测试含正反例、`jsonschema` 全绿；
- [ ] 参考适配层在临时 home 自包含跑通 `run → awaiting_approval → approve/recover → inspect` 与 SSE/NDJSON 事件，测试覆盖成功路径与错误码映射；
- [ ] A1–A4 四条在契约/参考适配/测试中有可指认落点，且「不吸收」红线未被触碰；
- [ ] 全量门禁绿：`pytest -q`、`ruff`、`mypy src`、`check-compatibility.py`（v0.7.0 + v0.8.0）、`check-demo-sync.py`、`tests/test_interfaces_doc.py`、`scripts/check-coverage.py`；
- [ ] README/文档明确跨技术栈对接边界与 ADR 17/18/19/20 约束，不宣称 core 提供服务端。

## DoD

验收通过 → 按 #80 提交 → 回填台账/里程碑 → `status.json` 置 `completed`。
