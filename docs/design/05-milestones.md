# 05 里程碑与迭代队列
> 适用版本：0.11 开发线（`0.11.0.dev0`）；最近发布 `v0.10.0`；版本状态见 [README](../README.md#版本状态)。

> 目标：把框架的演进拆成可独立验收的迭代，每个迭代有票、依赖、出口判据与真实读数。
> 排序规则：C0 阻断 → 口径票 → 宽面重构 → 依赖它的功能 → 工程收尾；
> 排序轴取「最长外部周期」，不按依赖串行位置。
> 本文件是 live 路线图真源；重排记录与历史沿革见「重排记录」段与 `docs/.threeforge/tasks/`。

## 当前执行队列（2026-12-29 重排）

| 序 | 迭代 / 线 | GitHub 里程碑 | 票 | 定位与收官判据 |
|---:|---|---|---|---|
| 1 | 迭代 40（单票补强线） | #39 迭代 40: 应用后端对接契约 + 参考适配层 | #80 | 口径先落（契约文档 + 机器可读 Schema + 一致性门禁）→ 参考适配层（stdlib）与 smoke 测试 → 全量门禁；core 保持零依赖库定位（ADR 18/20），不阻塞其它线 |
| ∥ | 并行线：PyPI Trusted Publishing | #40 并行线: PyPI Trusted Publishing（外部账号配置） | #31 | 外部账号配置阻塞，不进施工队列、不阻塞迭代 40；恢复条件与影响面见票面四段评论 |

- **backlog**：#6「backlog: 需求驱动（未排期）」0 issue，不计入在跑迭代数、不排施工队列。
- **待裁决候选（未立票、未建里程碑）**：
  1. B 方案框架级 `memory_provider` / `context_provider` 扩展点：标 `needs_architecture`，需先写 ADR 23/24 并评审与 checkpointer No-Go / ADR 20 的兼容性；
  2. Web 工作台前端项目 + 应用后端服务落地：需先拍板「本地 Web 工作台优先 + FastAPI 应用后端」架构与长期记忆落点（方案 A：后端侧承载）。

## 已完成基线（最近迭代）

| 迭代 | GitHub 里程碑 | 版本 | 票 | 交付与证据 |
|---|---|---|---|---|
| 迭代 18（已收口） | #17（已完成，#31 已迁出） | - | #31 已迁并行线 | 发布与质量门禁落地；仅外部 PyPI 账号配置迁出 |
| 迭代 28（已完成） | #27 分发门槛 provider=none | v0.5.0 | #68 | 已发布，Codex 对抗闭环 |
| 迭代 29（已完成） | #29 免订阅托管网关原型 | 开入 v0.6.0 | #69 #43 | ADR 17 + 示例，Codex 对抗闭环 |
| 迭代 30（已完成） | #28 多租户隔离 | 开入 v0.6.0 | #44 | ADR 18 + 隔离原语，Codex 对抗闭环 |
| 迭代 31（已完成） | #30 性能基线 + 持久化演进 + full_demo | 开入 v0.7.0 | #45 #54 #70 | Codex 对抗闭环 |
| 迭代 34（已完成） | #33 schema_version 信封与 v0->v1 迁移 | 开入 v0.7.0 | #71 | Codex 对抗闭环 |
| 迭代 35（已完成） | #34 插件系统与热插拔 | v0.8.0 | #72 | ADR 21 + `plugins` 核心/热插拔 + AI 友好 CLI |
| 迭代 36（已完成） | #35 测试补齐 + 文档完善 + PPT 插件编排 demo | v0.9.0 | #73 #74 #75 | 测试矩阵 + 通俗手册 + PPT 插件 demo |
| 迭代 38（已完成） | #36 通用插件系统 + node_factory 迁移 + 声明式节点插件 | v0.10.0 | #78 #77 #76 | ADR 22 + loader 注册表 + 声明式插件；v0.10.0 已发布，四轮 Codex 对抗 go |
| 迭代 39（已完成） | #37（已完成）通用插件系统验收 demo | 0.11.0.dev0 线 | #79 | `python -m full_demo plugin generic-demo` + 总剧本测试 + D16；1403 passed / 34 skipped，Codex 复审 go（`0afd1da`） |

## 重排记录（2026-12-29）

1. **触发**：#80 建号后游离（milestone=NULL），且 `docs/design/05-milestones.md` 停在迭代 38、`TODO.md` 的待办行仍挂着已关闭的 #15/#7，三线不一致。
2. **空壳退号**：关闭的 #37「迭代 39: node_factory 迁移到通用插件系统」、#38「迭代 40: 声明式节点插件」均为按 #78→#77→#76 拆分时留下的 0/0 空壳（内容已并入迭代 38）。#37 改为「（已完成）迭代 39: 通用插件系统验收 demo」并按号挂 #79（修复 closed 票未挂里程碑的历史偏差）；#38 改为「归档: 声明式节点插件（已并入迭代 38，空壳退号）」，让出「迭代 40」号位。
3. **外部阻塞分流**：#31 迁入新并行线 #40 并追加四段口径；#17 在 `open_issues == 0` 后关闭改名「（已完成）迭代 18: 发布与质量门禁（#31 已迁出）」。
4. **新执行档**：新建 #39「迭代 40: 应用后端对接契约 + 参考适配层」并挂 #80（单票补强线）；#6 backlog 描述补记两项待裁决候选。
5. **口径对齐**：`docs/.threeforge/tasks/TODO.md` 同步在跑/已完成/并行线；`docs/README.md` 索引指向本文件。

## M0 立项与首次提取（v0.0.1，已完成）

**范围**：从 GDW 提取 clock/store/spec/state/minigraph/gate/interaction/cli/llm/runtime，
最小 demo（entry → work → gate），双下游审计矩阵立项。

**出口读数**：`pytest` 10 passed；`ruff` 全绿；demo run → gate（exit 0）→ approve（done）→ reject（计数 +1）。

## M1 LangGraph-first 反哺（v0.1.0，已完成）

**范围**：引擎解析 + LangGraph 适配器、双引擎 parity、reducer/未知键、会话编排、锁加固、
LLM transport、补丁工具链、产物清单、测试基座、三锻文档全套。

**出口读数**：

| # | 命令 | 读数 |
|---|---|---|
| 1 | `pytest -q` | 96 passed |
| 2 | `ruff check .` | All checks passed |
| 3 | `full_demo graph engine` | `{"engine": "langgraph"}`（装了 langgraph） |
| 4 | 双引擎 run 同 seed | 终态 / events / work_value 一致 |
| 5 | `run --fail` → `resume --recover` | exit 1 → awaiting_approval |
| 6 | GitHub Actions | 11/11 job 绿（lint + 9 组零依赖矩阵 + LangGraph job） |

## 迭代队列（M2+ 重排）

> T1…T14 仅在本文件内有效（当时无 GitHub 台账）；0.3 起票号已同步到 GitHub issue 与里程碑（各票标 `#N`）。
> 每迭代 2–3 票（同文件面可 4 票）；批间门：前一迭代出口判据全绿才开下一迭代。

### 迭代 1 · 发布解锁（C0，3 票）

| 票 | 内容 | 依赖 | 出口 |
|---|---|---|---|
| T1 | 框架 `v0.1.0` tag + GitHub Release（wheel/sdist 资产） | — | `gh release view v0.1.0` 有资产 |
| T2 | GDW CI 改为安装框架（钉 tag 或 git URL） | T1 | GDW 两项 CI must_fix 转绿 |
| T3 | GDW v0.8 提交并 push | T2 | GDW CI 全绿 |

**排序理由**：GDW 的 CI 红是「当场能看见的坏」（C0），且发布链是当前最长的外部周期；
先启动它，后续迭代的编码可与之并行。

### 迭代 2 · 契约口径（3 票，决策为主）

| 票 | 内容 | 依赖 | 出口 |
|---|---|---|---|
| T4 | `Runtime` 是否内置 `rng` / `llm` 字段（O7） | — | 决策写入 `design-freeze` |
| T5 | 通用补丁 verify 助手评估（O8） | — | Go/No-Go + 理由 |
| T6 | 0.2 API 清单 + 弃用策略草案（CHANGELOG 起步） | — | 清单入库，待迁移反馈定稿 |

**排序理由**：口径票会变成后续每张票的判定标准；T4/T5 直接影响 BFL 迁移的接口选择，
必须在宽面迁移前拍板。

### 迭代 3 · BFL 迁移（宽面重构，3 票同文件面）

| 票 | 内容 | 依赖 | 出口 |
|---|---|---|---|
| T7a | BFL 存储 / 锁 / 会话迁到 `store` + `session` | T4 | BFL 存储类测试绿 |
| T7b | BFL 补丁工具链迁到 `toolkit` | T5 | BFL apply/revert 测试绿 |
| T7c | BFL LLM transport 迁到 `llm`（前缀参数化） | T6 | BFL 离线测试绿 |

**合并理由**：三票共改同一批文件（`runner.py` / `tools.py` / `llm.py`），拆开会在同一批文件上二次触碰。
**出口**：BFL 既有测试全绿 + 双引擎 parity + CLI 读数逐字段对照旧版。

### 迭代 4 · API 冻结 + LangGraph 能力决策（2 票）

| 票 | 内容 | 依赖 | 出口 |
|---|---|---|---|
| T8 | 0.2 API 冻结定稿（含弃用策略与 CHANGELOG） | T7a–c | `03-interfaces` 与代码一致 |
| T9 | LangGraph 原生能力（checkpointer / interrupt / 并行）parity 重评估 | T8 | Go（出设计文档）或 No-Go |

**排序理由**：冻结必须吸收迁移反馈；原生能力涉及通道模型，须在冻结口径下评估。

### 迭代 5 · 能力扩展（2 票）

| 票 | 内容 | 依赖 | 出口 |
|---|---|---|---|
| T10 | LLM 流式输出（若 T9 Go，则并入原生能力适配） | T8 / T9 | 有测试的流式接口 |
| T11 | 第三个下游脚手架验证（照 `06-scaffold-guide` 从零起项目） | T8 | 全绿且未复制框架代码 |

### 迭代 6 · 工程收尾（3 票）

| 票 | 内容 | 依赖 | 出口 |
|---|---|---|---|
| T12 | CI 硬化：action 版本（Node 20 弃用）、覆盖率读数 | — | 无弃用告警，覆盖率入库 |
| T13 | 包索引发布（可选） | T8 | 可重复的发布命令 |
| T14 | 文档全量同步（`coding-result` / `design-freeze` / README） | 全部 | 文档与代码零漂移 |

## 依赖图（无环）

```text
T1 ─► T2 ─► T3
T4 ─► T7a ─┐
T5 ─► T7b ─┼─► T8 ─► T9 ─► T10
T6 ─► T7c ─┘     └─► T11
                  └─► T13
T12（独立）         T14（全部之后）
```

## 依赖声明复核（重排时逐条查过）

| 检查 | 结论 |
|---|---|
| 自指 | 无 |
| 指向前置链之外的平台 | 无（T2 只需公开仓，已具备） |
| 同义反复 / 已交付 | 无 |
| 可并行 | T1 链 与 迭代 2 的决策可并行；T12 全程独立 |

## 执行状态（2026-12-19 无人值守推进）

| 迭代 | 票 | 状态 | 证据 / 说明 |
|---|---|---|---|
| 1 | T1 | ✅ 完成 | tag `v0.1.0` + Release（wheel/sdist 资产） |
| 1 | T2 | ✅ 完成 | GDW CI 从公开仓 tag 安装框架 + 双引擎矩阵（`df39d04`） |
| 1 | T3 | ✅ 完成 | GDW v0.8 推送（`546c08b`） |
| 2 | T4/T5 | ✅ 定案 | `design-freeze` §3-B：Runtime 不加 rng/llm；不做通用 verify（将来若做走中性 probe） |
| 2 | T6 | ✅ 草案 | `design-freeze` §3-C：API 三层稳定度 + 弃用策略 |
| 3 | T7a/T7b | ⏸ 推迟 | BFL 上游并发开发；工具链/runner 迁移待上游稳定 |
| 3 | T7c | ✅ 完成 | BFL LLM 层迁移（`37e89ea`） |
| 3 | 图装配 | ✅ 已合并 | BFL main `747a831`：`phase`→`mode`、GraphSpec/compile_graph、删除本地 minigraph；双引擎 190 tests OK，CI 9/9 |
| 4 | T8 | ✅ 定稿 | 0.2 API 冻结（`design-freeze` §3-C），随 v0.2.0 发布 |
| 4 | T9 | ✅ 完成 | `07-langgraph-native.md`：interrupt/并行 No-Go，checkpointer 依赖 interrupt |
| 5 | T10 | ✅ 完成 | `llm.stream()`（SSE、首块前重试、读取上限、脱敏）；28 项 LLM 测试 |
| 5 | T11 | ✅ 完成 | `examples/review_loop`：只写业务节点，自定义 app_dir，双引擎通过 |
| 6 | T12 | ✅ 完成 | action 升到 checkout@v7 / setup-python@v7（两仓） |
| 6 | T13 | ⏭ 暂不发布（won't-do） | 2026-12-19 确认：下游用 git tag / Release wheel；`release.yml` 保留，配好 publisher 并置 `PYPI_TRUSTED_PUBLISHING=true` 即可启用 |
| 6 | T14 | ✅ 完成 | 本轮文档回填 |

## 迭代队列（0.3 重排 · 2026-12-20）

> 背景：0.2 线已收口（v0.2.1 发布；T13 定 won't-do；BFL 图装配已并入 main）。旧队列只剩两条外部链，
> 外加一个被「已完成」票吞掉的漏项。
> 排序轴：最长外部周期先启动（并行线不占编码位）；本仓可当场闭环的票排执行位。
> 版本口径：**v0.3.0 延后**，包含迭代 7–10 全部内容，迭代 10 收尾后统一发布（2026-12-20 裁定）。

### 并行线（等外部，不占编码位）

| 线 | 票 | 状态 | 前置 / 解锁动作 |
|---|---|---|---|
| BFL 迁移收尾 | T7a（#3）存储/锁/会话、T7b（#4）补丁工具链 | ✅ 完成（2026-12-20） | BFL 提交 `c79a9ec`/`d3ed0ed`/`dd6481c`；CI 红根因 = 私有仓 Actions 账单 + `bootstrap.py` 钉旧框架版本，已修（BFL `8b50705`）且 CI 全绿（run 50641579519）；本地 243 passed / 2 skipped / 96 subtests |
| GDW CI | （#5）`file -I` 编码断言在 runner 全量失败 | ✅ 已解决（2026-12-20 复证） | GDW 最新 CI（1ea6625）三作业全绿，Encoding 断言在案；票已关闭 |

### 迭代 7 · 本仓收尾补漏（2 票）

| 票 | 内容 | 依赖 | 出口 |
|---|---|---|---|
| T15（#2） | 覆盖率读数入 CI（T12 漏项：旧票只交付了 action 升级，覆盖率从未落地） | — | pytest-cov 接入；基线读数写入 `design-freeze` §4；CI 有 coverage 作业 |
| T16（#6） | 文档同步：`design-freeze` §2 遗留项状态回填、05 头部状态、§6 与 §3-B 的 T4/T5 口径统一 | T15 | grep 核对无旧状态残留 |

**执行状态（2026-12-20 无人值守）**：T15 ✅ `e2f6e22`（覆盖率基线 71% 入库；CI coverage 作业已就位，**待推送后由 CI 验证**）；T16 ✅ `2548c4d`（usage 路径/Windows 说明、T4/T5 口径以 §3-B 为准、版本叙述）。

### 迭代 8 · 图编排与工具循环（2 票）

| 票 | 内容 | 依赖 | 出口 |
|---|---|---|---|
| #8 | per-task DAG 规格与动态构图（`graph/spec.py` 动态化；校验环 / 未知节点 / 悬空边；双引擎一致） | — | 同 CLI 对两个 DAG 跑出不同阶段序列；旧静态 DAG 行为不变 |
| #9 | 工具调用循环原语（工具注册表、LLM 工具选择节点、步数 / 时间预算、结果截断归档、reducer 兼容） | #8（图面） | mock LLM 连续调 2 个工具后收敛；超限明确失败；工具异常不中断 |

> 排序理由：#8 是宽面重构（`graph/spec.py` 被后续票依赖），必须先于 #9；两票同改 graph/state 面，合并为一个迭代。

**执行状态（2026-12-20 无人值守）**：#8 ✅ `d169ded`、#9 ✅ `40de2d8`（设计 `1847a41`）。Codex 对抗两轮：首轮 7 must_fix → 定向复审 M3 未闭合 + 1 optional → 收尾后 main 亲测（executor/archive 抛 `ToolLoopError` 无原文泄漏、归档失败保留结果）。全量 315 passed / 7 skipped（本机，`patch` 可用；无 langgraph 的 parity 显式 skip），ruff 全绿。

### 迭代 9 · 调试会话协议基类（1 票）

| 票 | 内容 | 依赖 | 出口 |
|---|---|---|---|
| #10 | DAP 客户端 + 传输无关基类（帧解析、请求响应关联、事件队列、超时、进程清理） | — | fake DAP 会话测试；半截帧 / EOF / 超时明确报错 |

**执行状态（2026-12-20 无人值守）**：#10 ✅ `e1e744b`。Codex 对抗两轮：首轮 6 must_fix（有界 close、短写、take_response 终止语义、Content-Length、close 幂等、独立 watchdog）→ 定向复审 M4/M6 未闭合 → 收尾（含突变回归自检）。50 例 DAP 测试；全量 365 passed / 7 skipped；ruff 0.17.8 与 0.15.20 双绿。

### 迭代 10 · 检索与采样原语（3 票，v0.3.0 收口）

| 票 | 内容 | 依赖 | 出口 |
|---|---|---|---|
| #13 | CDP 客户端（JSON-RPC over WebSocket，可选 extra；复用 #10 基类） | #10 | 真实 Node inspector（缺失时 skip）；并发串行化 / 事件顺序 / 超时；WebSocket 不引硬依赖 |
| #11 | 上下文检索原语（关键词检索、片段窗口、文档索引、截断策略、路径约束） | — | 截断保留目标行附近；`../` 逃逸拒绝；二进制 / 超大跳过；按标题取段落 |
| #12 | 采样与监控会话原语（start / sample×N / stop、快照落盘、diff、阈值判定、artifacts 衔接） | — | 单调增长判泄漏、平稳判正常；阈值边界；超次数 / 时长正常收尾 |

**执行状态（2026-12-20 无人值守）**：#13 ✅ `90639aa`、#11 ✅ `75001e0`、#12 ✅ `6f4449c`。Codex 对抗两轮：首轮 11 must_fix → 定向复审 9/11 确认 + M4/M5/R1 收尾 → 全部闭合（#13 附 8 项突变自检）。全量 501 passed / 7 skipped；ruff 0.17.8 与 0.15.20 双绿。

### backlog（需求驱动，未排期）

| 票 | 内容 | 触发条件 |
|---|---|---|
| T17（#7） | LangGraph 原生能力（interrupt / checkpointer / 并行）重评估 | 任一下游提出需求；基线见 `07-langgraph-native.md` |

### 已完成（留档追溯）

| 票 | 内容 | 证据 |
|---|---|---|
| #1 | provider 登录验证模块（不读凭据，多 provider 可扩展；来自 BFL #28） | ✅ `63d8632`：Codex 对抗三轮收敛；188 passed / 1 skipped（POSIX-only 用例在 Windows 跳过） |

### 依赖声明复核（0.3 重排）

| 检查 | 结论 |
|---|---|
| 自指 | 无 |
| 指向前置链之外的平台 | 无：T7a/T7b 依赖的 BFL 有本地检出（只是并发开发中）；GDW CI 是并行线，不阻塞执行位 |
| 同义反复 / 已交付 | 剔除 T13（won't-do）；O4 CI 矩阵已在 `ci.yml` 交付（3 OS × py3.10/3.12/3.14 + langgraph 作业），不再立票 |
| 可并行 | 并行线与迭代 7 完全独立；迭代 9 / 10 与迭代 8 各自独立文件面，可并行 |
| 宽面重构先后 | #8（graph/spec 动态化）先于 #9（依赖图面），已同迭代排序 |

## 0.3.x 后续档（2026-12-20 建）

| 里程碑 | 内容 |
|---|---|
| v0.3.1 | ✅ 已发布（2026-12-20，文档/台账同步，无代码变更）；BFL 收口 #3/#4 已关闭 |
| v0.3.2 | ✅ 已发布（2026-12-21）：全功能 demo（#16 父票）拆 5 迭代 11–15，单 demo 合并（minimal_demo + review_loop → full_demo） |
| v0.3.3 | ✅ 已发布（2026-12-21，`f9a28e0`）：OpenCode 订阅直连（#30），登录验证后经本地 server 使用订阅（不导出 key） |
| v0.3.4 | ✅ 已发布（2026-12-21，`364fc48`）：登录检查真根因修复（`auth list` + 文件捕获）、demo 订阅子命令、DAP 超时去竞态 |
| 迭代 17 | #15 通用对外配置骨架（下游可扩展）+ 知识库路径接入检索 + 候选字段审计 |
| backlog | #7 原生能力重评估（需求驱动） |

**迭代 17 执行状态**：✅（2026-12-21）：#15 交付 `35b3759`；Codex 两轮 must_fix 全部闭合；全量 708 passed / 9 skipped；ruff 双版本绿。

## 0.4 线：框架底座补强（2026-12-22 评估后建）

> 来源：框架成熟度评估（工程成熟度高 / 框架成熟度中 / 商业底座低）。P0 商业阻断 → P1 工程补强 → P2 生态。

| 迭代 | 里程碑 | 票 |
|---|---|---|
| 迭代 18 · 发布与质量门禁 | #17 | #31 PyPI 发布（推翻 won't-do 口径）· #32 覆盖率阈值 · #33 测试稳定性治理 |
| 迭代 19 · 类型与可观测 | #18 | #34 类型检查（mypy/pyright）· #35 可观测性钩子 · #36 跨模块异常层级 |
| 迭代 20 · 并发与并行能力 | #19 | #7（升级为实施）· #37 interrupt / checkpointer / 并行 · #38 并行分支 GraphSpec 契约 |
| 迭代 21 · 文档与生态 | #20 | #39 API 参考自动生成 · #40 迁移指南与弃用流程 · #41 CONTRIBUTING/SECURITY/CODE_OF_CONDUCT |
| 迭代 22 · 决策原语（JEV 兼容） | #21 | #42 决策原语（choice / noul / score → 概率 + 置信度，确定性启发式 + LLM 后端） |
| backlog | #6 | #43 服务化 · #44 多租户 · #45 benchmark |

**迭代 23 · 全面审计修复（2026-12-22 建）**：全面缺口审计（Codex 对抗 + 独立子代理，去重 42 条：🔴1/🟠16/🟡25）→ `docs/.threeforge/tasks/20261222-v035-audit-gap/VERDICT.md` 判「需修复」。P0/P1 分 7 票：迭代 23 = #47 恢复一致性 · #48 存储锁边界 · #49 子进程边界 · #50 发布打包 · #51 测试覆盖率 · #52 文档漂移 · #53 小修；#54 进 backlog。唯一 🔴 C01 已修（`c2097ec`）。
**迭代拆分（2026-12-22 重排，每迭代 2 票）**：迭代 23 恢复与存储边界（#47 #48）→ 迭代 24 发布与质量治理（#50 #51）→ 迭代 25 运行时边界与小修（#49 #53）→ 迭代 26 文档漂移清扫（#52）。P0 集中在迭代 23–24。依赖复核：无自指、无游离票；#31（PyPI）仍等外部配置。
**迭代 23 执行状态**：✅（2026-12-22）：#47 交付 `ad9a7a8`、#48 交付 `ca6a254`；Codex 两轮 must_fix 全部闭合（恢复元数据 fail-closed、替换重试仅限 Windows、受信根全覆盖、TOCTOU 承诺收窄、断电保证分级、mutex 分段循环）；948 passed / 33 skipped（无 langgraph）、982 passed / 5 skipped（双引擎）；ruff 与 mypy 全绿。
**迭代 24 执行状态**：✅（2026-12-22）：#50 交付 `c7e334a`、#51 交付 `2ba6187`；开发线版本 0.4.0.dev0、发布门禁（tag==版本==产物、拒 .dev、verify 依赖）、wheel/extras 验收、供应链（dependabot/CodeQL/SBOM/attestation）、示例独立发行、覆盖率 83.92% + 模块下限、CDP 作业、nightly 矩阵、skip 基线；Codex 两轮 must_fix 全部闭合；980 passed / 33 skipped（无 langgraph）、1014 passed / 5 skipped（双引擎）；ruff 与 mypy 全绿。
**迭代 25 执行状态**：✅（2026-12-23）：#49 交付 `ff1119c`、#53 交付 `2e6efaf`；共享子进程执行件（总时限/可中断 stdin/有界输出/进程树清理）、SSE/DAP/CDP 摄取上限、CLI 兜底口径、env 覆盖语义、LLM 配置显式错误、补丁回滚漂移检测、api_key 序列化剥离、诊断只落安全摘要；Codex 两轮 must_fix 全部闭合；1016 passed / 34 skipped（无 langgraph）、1051 passed / 5 skipped（双引擎）；ruff 与 mypy 全绿。
**迭代 26 执行状态**：✅（2026-12-23）：#52 交付 `6f78aa6`；接口文档补 decision/observability/errors 并自动对账（14 模块 / 153 导入 / 签名校验）、版本状态表、迁移指南副作用条件、发布检查表、release verify 对齐全部门禁；Codex 两轮 10 must_fix 全部闭合；1021 passed / 34 skipped（无 langgraph）、1056 passed / 5 skipped（双引擎）；覆盖率 84.68%；ruff 与 mypy 全绿。
**审计修复战果**（迭代 23–26）：42 条审计发现中 P0/P1 全部修复，P2 大部分随票修复；剩余 #31（PyPI 外部配置）、#54（持久化 schema 演进 / 外部副作用语义，backlog）、#43–#45（backlog）。

**批序（2026-12-22 重排）**：
- 迭代 18：B1 #33 → B2 #32 → B3 #31（PyPI publisher 外部配置可并行启动；最长外部周期排头）
- 迭代 19：B1 #34 → B2 #36 → B3 #35（宽面重构先于依赖它的钩子）
- 迭代 20：B1 #7 → B2 #38 → B3 #37（口径票打头 → 契约宽面 → 实施）
- 迭代 21：B1 #39 → B2 #40 → B3 #41
- 迭代 22：#42（单票成档；排在 #35/#36 之后，新模块直接带观测钩子与统一异常）

依赖声明复核：无自指；无指向前置链之外的平台；无同义反复；#32 建在 #33 之上、#37 依赖 #7 与 #38。

**迭代 18 执行状态**：✅ #33/#32 交付 `7b32f4e`；#31 仓库侧就绪（PyPI trusted publisher 为门外项，保持 open）。Codex 一轮 3 must_fix 全部闭合；713 passed / 9 skipped（连续两次）；ruff 双版本绿。
**迭代 19 执行状态**：✅（2026-12-21）：#34/#36/#35 交付 `c61408f`；锻 B 降级（Codex 额度上限 → general 子代理），1 must_fix 闭合；811 passed / 9 skipped；ruff 与 mypy（36 文件）全绿。
**迭代 20 执行状态**：✅（2026-12-22）：#7（ADR 15）/ #38 / #37 交付 `1c32bb8`；#46 收口 `7496e27`（并行 parity 四问题）；锻 B 经 oc 备援通道，全部 must_fix 闭合；834 passed / 31 skipped（无 langgraph）、866 passed / 5 skipped（langgraph 双引擎）；ruff 与 mypy 全绿。
**迭代 21 执行状态**：✅（2026-12-22）：#39/#40/#41 交付 `d3bca65`；Codex 一轮 8 must_fix + 3 optional 闭合；API 文档可生成、MIGRATION 17 条、协作文件齐；834 passed / 31 skipped；ruff 绿。
**迭代 22 执行状态**：✅（2026-12-22）：#42 交付 `8b29e91`；Codex 一轮 6 must_fix 全部闭合；897 passed / 31 skipped；ruff 与 mypy 全绿。0.4 线已排迭代全部完成（#31 待 PyPI 外部配置；#43–#45 backlog）。

**执行状态**：迭代 11 ✅（2026-12-21）：#17/#18/#19 交付 `c7452d6`；Codex 一轮 6 must_fix 全部闭合；全量 522 passed / 7 skipped；wheel 非 editable 冒烟通过。
迭代 12 ✅（2026-12-21）：#20/#21/#22 交付 `44d07fe`；Codex 一轮 6 must_fix 全部闭合；全量 537 passed / 7 skipped。
迭代 13 ✅（2026-12-21）：#23/#24 交付 `1ef5d7b`；Codex 一轮 5 must_fix 全部闭合；全量 550 passed / 7 skipped。
迭代 14 ✅（2026-12-21）：#25/#26 交付 `02087bc`；Codex 一轮 5 must_fix 全部闭合；全量 557 passed / 7 skipped。
迭代 15 ✅（2026-12-21）：#27/#28/#29 交付 `a32f3b8`；Codex 一轮 7 must_fix 全部闭合；全量 579 passed / 7 skipped。**v0.3.2 全功能 demo 收官**（13 票全部交付）。
v0.3.3 ✅（2026-12-21）：#30 交付 `f9a28e0`；订阅直连实测可调 `opencode-go/subq-savant-1.4-free`；付费模型受账户额度限制（非代码问题）。
v0.3.4 ✅（2026-12-21）：`364fc48`；登录检查根因（缺 `auth list` 参数 + 管道捕获挂死）、demo 订阅子命令、DAP 超时去竞态；CI 12/12 绿。
队列（2026-12-21 重排）：迭代 17 = #15 通用对外配置；backlog = #7。

