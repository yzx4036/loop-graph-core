# 05 里程碑：从提取到脚手架

> 目标：把框架的演进拆成可独立验收的里程碑，每个里程碑都有出口判据与真实读数。
> 状态：M0/M1 已完成；M2/M3 是后续计划（不在 0.1.0 承诺内）。

## M0 立项与首次提取（v0.0.1，已完成）

**范围**：从 GDW 提取 clock/store/spec/state/minigraph/gate/interaction/cli/llm/runtime，
最小 demo（entry → work → gate），双下游审计矩阵立项。

**出口判据**：

```bash
.venv/bin/pytest -q      # 10 passed
.venv/bin/ruff check .   # All checks passed
```

**读数**：`10 passed`；demo run → gate（exit 0）→ approve（done）→ reject（计数 +1）。

## M1 LangGraph-first 反哺（v0.1.0，本轮完成）

**范围**：

- 引擎解析与 LangGraph 适配器（单通道 + 包装器），双引擎 parity 测试；
- reducer / 未知键校验；
- 会话编排（run/resume/recover/失败快照/自动审批/私有键）；
- 锁加固（进程内互斥、inode 复检、空闲清理、仓库级锁）；
- LLM 真实 transport（两类 provider、错误分类、重试）；
- 补丁工具链（解析、路径守卫、沙箱、备份/回滚）；
- 产物清单/导出、确定性守卫与测试基座；
- 文档体系（产品/需求/图/接口/架构/里程碑/脚手架/定案 + 使用手册 + 审计）。

**出口判据**：

```bash
.venv/bin/pytest -q        # 96 passed
.venv/bin/ruff check .     # All checks passed
.venv/bin/python -m minimal_demo --home /tmp/lgc engine
# {"engine": "langgraph"}（已安装 langgraph）
```

**读数**：

| # | 命令 | 读数 |
|---|---|---|
| 1 | `pytest -q` | `96 passed` |
| 2 | `ruff check .` | `All checks passed!` |
| 3 | `minimal_demo engine` | `{"engine": "langgraph"}` |
| 4 | `run --engine minigraph --seed 42` | `awaiting_approval`，`work#1=0.639427` |
| 5 | `run --engine langgraph --seed 42` | 同上（终态与 events 一致） |
| 6 | `run --fail` → `resume --recover` | exit 1（failure.json 可恢复）→ awaiting_approval |
| 7 | `resume --reject` → `resume --approve` | gate_rejections 1 → done；history 3 轮 |

## M2 下游迁移（计划）

**范围**：把 GDW 与 BFL 改为依赖本框架：

1. GDW：`store/clock/llm/spec/state/minigraph/gate` 换成框架导入，保留业务节点；
   以 GDW 既有测试套件为回归网；`GDW_ENGINE` 语义由下游 CLI 决定。
2. BFL：`runner/tools/llm/runtime` 换成本框架的 session/toolkit/llm；
   保留补丁 verify 的业务语义；既有引擎 parity 测试保留。
3. 每仓迁移分阶段、可回退；不改变各自 CLI 契约。

**出口判据**：

```bash
# 每个下游仓
<下游既有测试命令>     # 全绿
<下游 CLI 冒烟>        # 与迁移前逐字段一致（result JSON / 退出码）
```

**风险**：两仓语义漂移（state 键、退出码、环境变量前缀）→ 用 parity 场景与
「迁移前后同一命令读数对照」缓解。

## M3 发布与生态（计划）

**范围**：

- 0.2 API 冻结：`design-freeze` 的遗留项收口；
- CI 矩阵（Linux/macOS/Windows × Python 3.10/3.12/3.14；有/无 langgraph）；
  **框架仓的 CI 已落地**（`.github/workflows/ci.yml`：lint + 9 组零依赖矩阵 + langgraph job）；
- 下游 CI 的安装方式：框架仓已公开（MIT，2026-12-18），下游可直接
  `pip install git+https://github.com/yzx4036/loop-graph-core`（建议钉 tag/commit）；
- 发布到包索引（可选）、CHANGELOG、版本策略；
- 第三个下游脚手架验证（用 `06-scaffold-guide` 从零起一个项目）。

**出口判据**：

```bash
# 在每个矩阵组合
pytest -q && ruff check .
# 无 langgraph 的环境
LOOP_ENGINE=minigraph pytest -q
# 第三个下游
<脚手架项目的 pytest>   # 全绿，且没有复制 store/gate/cli/llm/session
```

## 里程碑依赖

```text
M0 ──► M1 ──► M2 ──► M3
              │
              └─ 下游迁移反馈 → design-freeze 遗留项 → M3
```
