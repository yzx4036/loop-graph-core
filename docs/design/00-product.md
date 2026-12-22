# 00 产品：迭代图框架 loop-graph-core
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 目标：定义这个框架服务谁、解决什么问题、不做什么，以及「成功」如何被验证。
> 版本 0.1.0 · 文档遵循三锻范式（产品 → 需求 → 图 → 接口 → 架构 → 里程碑 → 定案）。

## 1. 一句话定位

`loop-graph-core` 是一个 **LangGraph 优先、零依赖可降级**的 Python 迭代图框架：
把一次长流程迭代（生成 → 验证 → 评审 → 修订 → 人审门禁 → 恢复）跑成
**可恢复、可人审、可版本化、可审计**的图，并提供下游直接复用的线程存储、
会话编排、LLM 接入、产物清单与补丁工具链。

它不是领域工具：它不知道「游戏设计」或「补丁修复」；领域语义由下游节点注入。

## 2. 用户与场景

| 用户 | 场景 | 需要框架提供 |
|---|---|---|
| 下游业务仓（如 bugfix-loop、game-design-workbench） | 一次长流程迭代要跨进程暂停/恢复、要人审、要快照/回滚 | 图执行、state 契约、线程存储、门禁协议、CLI 契约 |
| 三锻编排层（main 人格） | 验收/回审下游产物；补丁候选要人审后落地 | 统一引擎、失败现场、补丁落地工具链 |
| 独立开发者 | 起一个新的「Agent 迭代循环」项目 | 可直接启动的脚手架 + 最小 demo + 文档 |

## 3. 要解决的问题（来自上游双仓实证）

1. **同一批机制被重复实现**：线程目录/锁/快照在 BFL 的 `runner.py` 与 GDW 的 `store.py` 各写一遍；
   LLM 接入、图执行、门禁协议同样双份。审计矩阵见 [../audit/upstream-audit.md](../audit/upstream-audit.md)。
2. **引擎策略自相矛盾**：BFL 是 LangGraph 优先，GDW 的 spike 判 LangGraph No-Go。
   分歧的根因是「state 语义被外包给引擎」：深拷贝隔离、逐步校验、phase/events 记账、异常现场。
3. **人审与恢复没有统一契约**：gate 落盘、entry 四入口、recover 白名单、failure.json 字段
   散在各仓的 CLI 里。
4. **下游接入成本高**：新项目要复制 store/gate/cli/llm 才能开始写业务。

## 4. 本框架的答案

- **引擎可换，语义不换**：LangGraph 负责拓扑与调度；框架在节点包装器里保持 state 语义，
  双引擎由 parity 测试锁定（[02-graph](02-graph.md) §4）。
- **一个规格驱动全部**：`GraphSpec(entry, nodes, edges, conditional_edges, parallel_edges)` 是单一真源，
  两引擎都从它编译。
- **线程即状态**：`<home>/<app_dir>/threads/<thread_id>/` 下是 state、快照、失败诊断、产物清单；
  跨进程恢复不依赖 checkpointer。
- **门禁是协议**：`entry_node` 四入口（run/approve/reject/recover）+ `gate_node` 落盘即 END。
- **下游只写业务**：state 键、节点、提示词、路由、业务错误类型、phase 白名单都由下游注入。

## 5. 非目标

| 非目标 | 理由 |
|---|---|
| 替代 LangGraph 的全部能力（并行、子图、interrupt、checkpointer） | 框架只用 LangGraph 的执行器；这些能力作为未来适配项，不在 0.1.0 契约内 |
| 提供业务节点 / 领域 schema / 提示词 | 框架与领域解耦 |
| Web 服务 / UI / 多租户数据库 | 线程目录即状态；部署形态由下游决定 |
| 内置向量库 / RAG / Agent 编排 DSL | 不是本框架要解决的问题 |
| 绑定某个 LLM 供应商 | provider 可插拔，mock 零配置可跑 |

## 6. 成功标准

1. 新下游**不复制** store/gate/cli/llm/session，就能跑通「run → 门禁 → resume」。
2. 同一个图规格在 minigraph 与 LangGraph 上，trace、终态、异常类型与失败现场一致（parity 测试）。
3. 无网络、未装 LangGraph 时，零依赖基线仍全绿。
4. 下游可只依赖标准库运行（LangGraph 为可选 extra）。
5. 文档足以让下游按 [06-scaffold-guide](06-scaffold-guide.md) 从零启动，不需要读源码。

## 7. 三锻位置

三锻 = **A coder 编码 → B Codex 对抗 → C main 验收**。本框架服务于这条流水线的底座：

| 锻 | 本框架的作用 |
|---|---|
| A | 下游业务仓用框架跑迭代图；失败快照与 recover 让返工可续 |
| B | 对抗审查只读线程产物（`inspect` / 快照 / artifacts 清单），不依赖进程内存 |
| C | main 用 `resume` 人审、`compare/rollback` 版本化、补丁工具链安全落地 |

## 8. 判读红线

- `awaiting_approval` **不是失败**：门禁等待是正常终点，用 `resume` 继续。
- `failed` 是**业务终态**还是**运行错误**，由下游的退出码契约决定；框架不替下游判断业务好坏。
- **verify 绿 ≠ 已修好**：验证只在隔离副本内成立（补丁工具链如此，下游验证语义同理）。
- **AI 自评 ≠ 玩家观察**：框架只提供证据承载，不给「好玩/正确」结论。
- `recover` 只对 `failure.json.recoverable=true` 且未超次数的失败有效；同一失败不许无限复活。
