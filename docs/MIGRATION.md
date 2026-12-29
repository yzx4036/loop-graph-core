# 迁移指南与弃用流程

> 面向下游（与本仓示例）的版本迁移说明：每个已发生的破坏性或语义变更一条，固定四段：
> **改了什么 / 为什么 / 怎么改 / 受影响 API 层**。条目编号（M1…）全局唯一，便于交叉引用。
>
> - 按目标 minor 分节，每节含该线的全部补丁版本（如「0.1 → 0.2」含 0.2.0 / 0.2.1）；
>   跨多个 minor 请逐节阅读。
> - 【下一 minor】= 尚未发布、已合并到 main 的行为（0.4 线）。
> - API 分层（稳定 / 实验 / 内部）见 [design-freeze §3-C](design/design-freeze.md)；
>   接口契约真源是 [03-interfaces.md](design/03-interfaces.md)，本文件只讲「怎么迁」。
> - §3-C 未列出的模块（0.3 线新增：`context` / `provider_login` / `subscription` /
>   `config` 等）不在稳定承诺清单内，升级时按实验层对待。
> - 只记录真实发生过的变更：条目来源是 CHANGELOG 与合并的代码，不写计划。
> **自 `v0.7.0` 起执行兼容升级契约（[ADR 20](design/20-compatibility-contract.md)）**：所有后续发布只允许向后兼容增量，禁止破坏性升级；公共 API 基准为 `docs/.compatibility/baseline-v0.7.0.json`，由 `scripts/check-compatibility.py` 在 CI/release 门禁。

## 0.1 → 0.2

### M1 · 0.2.0 API 冻结：稳定 / 实验分层生效

**改了什么**：0.2.0 起公共 API 分三层（稳定 / 实验 / 内部，design-freeze §3-C）。稳定层的
破坏性变更需要一个 minor 版本的公告 + 迁移说明；实验层可随时调整；内部层（`_` 前缀）无承诺。

**为什么**：0.1 的 API 全量无承诺，下游无法判断哪些 import 可以长期依赖。

**怎么改**：按 §3-C 盘点自己的 import；实验层用适配层隔开，升级时只改适配层；依赖版本按线钉住。

```diff
- loop-graph-core
+ loop-graph-core~=0.2.0     # 稳定层只在 minor 内升级；实验层升级前先读 CHANGELOG
```

```python
# 实验层（llm transport / toolkit / artifacts / testing）不要散落在业务里：
from myapp.llm_adapter import make_llm   # 自己的适配层包住实验实现
```

**受影响 API 层**：全部（政策本身）；稳定层获得「一个 minor 公告」的承诺。

### M2 · 0.2.0 `[langgraph]` extra 在 Python 3.10 上为空

**改了什么**：`[langgraph]` extra 带上 `; python_version >= '3.11'` 环境标记。Python 3.10 上
安装该 extra 不会装 langgraph，`HAS_LANGGRAPH` 为 `False`，引擎自动降级为 minigraph。

**为什么**：`langgraph>=1.3` 要求 Python>=3.11；没有标记时 3.10 上的依赖解析直接失败。

**怎么改**：3.10 用户显式接受 minigraph，或升级到 3.11+；CI 里期望 LangGraph 时断言
`HAS_LANGGRAPH`，不要只看「pip 没报错」。

```diff
- # 以为装了 extra 就一定有 langgraph
+ from loop_graph_core.graph import HAS_LANGGRAPH
+ assert HAS_LANGGRAPH, "需要 Python>=3.11 且安装 [langgraph] extra"
```

**受影响 API 层**：安装口径；`HAS_LANGGRAPH` 属 `graph`（稳定）。

### M3 · 0.2.1 CLI 输出统一 UTF-8（非 UTF-8 控制台）

**改了什么**：`emit_json` / `runtime_error` 写流之前把 stdout/stderr 切到 UTF-8
（`utf8_stream`；不支持 `reconfigure` 的流原样返回）。CLI 契约明确 stdout 是 UTF-8。

**为什么**：Windows 非 UTF-8 控制台（CI 上是 cp1252）输出中文会抛 `UnicodeEncodeError`，
成功路径变成崩溃。

**怎么改**：所有读取框架 CLI 子进程输出的测试/脚本按 UTF-8 解码，不依赖本地代码页。

```diff
- result = subprocess.run(cmd, capture_output=True, text=True)
+ result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
```

**受影响 API 层**：稳定（`cli`）。

## 0.2 → 0.3

### M4 · 0.3.0 共享脱敏加固（`redact_secrets`）

**改了什么**：`redact` 规则扩展：键值对支持带引号 / JSON / 转义 / 未闭合的值；独立凭据前缀
（`sk-`、`ghp_`、`xox…`）与不透明长串（≥16 字符、字母数字混合或含 base64 符号）都遮成 `***`。
`failure.json` 的 traceback 与 LLM 错误摘要共用同一套规则。

**为什么**：诊断文本可能被分享，旧规则漏掉 JSON 引号形式和裸 token。

**怎么改**：不要断言「精确脱敏后的全文」；断言敏感值不出现。

```diff
- assert redact_secrets("commit 0123abcd4567efgh") == "commit 0123abcd4567efgh"
+ assert redact_secrets("commit 0123abcd4567efgh") == "commit ***"
+ assert "abc123" not in redact_secrets("token: abc123")
```

**受影响 API 层**：`redact` 未列 §3-C，无稳定承诺；消费方是 `session`（稳定）与 `llm`（实验）。

### M5 · 0.3.0 dev extra 钉住 ruff（开发侧）

**改了什么**：dev extra 从未钉版本的 `ruff` 改为 `ruff==0.17.8`。

**为什么**：lint 可复现，不随最新规则漂移。

**怎么改**：重装 dev extra；本地其他 ruff 版本会被替换；新规则报错先确认是不是版本差异。

```diff
- pip install ruff
+ pip install -e ".[dev]"   # ruff==0.17.8
```

**受影响 API 层**：开发侧，不涉及运行时 API。

### M6 · 0.3.2 示例包收敛为 `full_demo`

**改了什么**：打包切到 `full_demo`；`minimal_demo` / `review_loop` 两个示例包删除，能力全部
并入 `python -m full_demo`。

**为什么**：三份示例重复维护；`full_demo` 覆盖框架全部能力并跟随迭代。

**怎么改**：命令换到 `full_demo` 的对应子命令；若作为包 import 过示例代码，迁移到
`full_demo` 的模块。

```diff
- python -m minimal_demo --home /tmp/lgc run --thread-id demo-1 --seed 42
+ python -m full_demo --home /tmp/lgc session run --thread-id demo-1 --seed 42
- python -m review_loop --home /tmp/rl run --thread-id r1 --topic 架构评审
+ python -m full_demo --home /tmp/rl review run --thread-id r1 --topic 架构评审
```

**受影响 API 层**：示例包（不是库 API；由 editable 安装提供）。

### M7 · 0.3.3 `subscription`：CLI 兜底拒绝批处理 / PowerShell 垫片

**改了什么**：新增 `subscription`（`OpenCodeServerLLM`）。HTTP 通道（urllib、禁用自动重定向）
为主，`opencode api` CLI 兜底；CLI 兜底在启动前解析命令首段，命中批处理（`cmd`）或
PowerShell（`powershell` / `pwsh`）垫片即拒绝并抛 `LLMPermanentError`：JSON 绝不经过命令解释器。

**为什么**：Windows 上全局安装的 `opencode` 常常是 `.cmd` / `.ps1` 垫片，把含用户内容的 JSON
交给解释器有注入风险。

**怎么改**：优先设 `LOOP_OPENCODE_SERVER_URL` 走 HTTP；必须用 CLI 时把 `OPENCODE_BIN` 指向
原生可执行文件（不是垫片）。

```diff
- # 只靠 PATH 上的 opencode.cmd
+ # 1) 首选 HTTP 通道
+ export LOOP_OPENCODE_SERVER_URL=http://127.0.0.1:4096
+ # 2) 或让 CLI 解析到原生可执行文件（不是 .cmd / .ps1 垫片）
+ export OPENCODE_BIN=/path/to/opencode.exe
```

**受影响 API 层**：`subscription` 未列 §3-C（0.3.3 新增）。

### M8 · 0.3.4 `provider_login`：`auth list` 真调用 + 临时文件捕获

**改了什么**：`OpenCodeAuthBackend` 真的追加 `auth list` 子命令（此前只启动裸 `opencode`，
进入交互式 TUI 后永久等待）；`_run_auth_list` 改用临时文件捕获 stdout/stderr（孙进程继承管道
写端时不再等不到 EOF）。超时仍终止进程树，超时读 `LOOP_PROVIDER_LOGIN_TIMEOUT`（缺省 10s）。

**为什么**：旧实现会在真实环境挂死；管道捕获在有孙进程时也会挂住。

**怎么改**：删掉围绕旧挂死的 workaround（外层 timeout、mock 交互进程）；测试改为用
`register_backend` 注入 fake `LoginBackend`。

```diff
- proc = subprocess.run(["opencode"], capture_output=True, timeout=5)   # 旧行为：交互式，必然超时
+ from loop_graph_core.provider_login import require_provider_login
+ require_provider_login("opencode-go")     # 现在真的跑 `opencode auth list`
```

**受影响 API 层**：`provider_login` 未列 §3-C（0.3.0 新增）。

### M9 · 0.3.5 `context`：`Match` 增加 `root` 字段（序列化键集变化）

**改了什么**：`Match` 增加 `root: str | None = None`；`Match.to_dict()` 的固定键集从
`file` / `line` / `text` 变为 `file` / `line` / `text` / `root`（单根检索 `root` 为 `None`）。
`search_files` / `DocIndex` 的根参数接受单根或根序列：多根按根顺序聚合，命中带 `root`，
`limit` 跨根共享。

**为什么**：多知识库根检索时，下游需要知道命中所属的根。

**怎么改**：消费 `to_dict()` 的代码接受 `root` 键；按键集精确断言的测试要更新；前三字段的
位置参数构造不变。

```diff
- assert set(hit.to_dict()) == {"file", "line", "text"}
+ assert set(hit.to_dict()) == {"file", "line", "text", "root"}
+ assert hit.root is None            # 单根调用语义不变
```

```diff
- matches = search_files(root_docs, keyword)
+ matches = search_files([root_docs, root_kb], keyword)   # 命中带 root；limit 跨根共享
```

**受影响 API 层**：`context` 未列 §3-C（0.3.0 新增）。

## 0.3 → 0.4【下一 minor，未发布】

> 以下条目均已合并到 main（#7 / #32 / #34 / #36 / #37 / #38 / #46 等），尚未随版本发布。

### M10 · 并行分支（BSP 超步模型）

**改了什么**：`GraphSpec.parallel_edges`（源 → 目标元组）表达 fan-out。一次 invoke = 若干
超步：当前 frontier 的全部节点读同一快照执行，partial 统一按节点名升序经 reducer 合并；
汇聚节点在同一超步被多条分支指向时只跑一次。两引擎的共同保证只有三条：**快照隔离**
（同一超步互不可见）、**确定性合并**（写入按节点名升序）、**汇聚去重**。执行顺序不同：
minigraph 顺序执行（按名序），LangGraph 在同一 superstep 里并发跑分支（完成顺序不定，
只有写入合并顺序是确定的）→ **下游不要依赖分支的执行顺序或外部副作用顺序**。
同一超步对同一键的多次写入必须有 reducer，否则 `StateValidationError`（歧义写，整批拒绝）。

**为什么**：多路生成 / 验证、多源审查是真实需求（ADR 15 把 0.2 的 No-Go 改为 Go）。

**怎么改**：用 `parallel_edges` 替换串行拼接；并行写同键时提供 `reducers`。

```diff
 spec = GraphSpec(
     entry="start",
     nodes={"start": start, "left": gen_a, "right": gen_b, "join": merge},
-    edges={"start": "left", "left": "right", "right": "join"},
+    parallel_edges={"start": ("left", "right")},
+    edges={"left": "join", "right": "join"},
 )
-compiled = compile_graph(spec, max_steps=44)
+compiled = compile_graph(spec, max_steps=44, reducers={"log": operator.add})
```

**受影响 API 层**：稳定（`graph`）。

### M11 · 递归预算改为「每超步 1 步」

**改了什么**：`max_steps` / `recursion_limit` 按超步计：同一超步 N 个节点合计 1 步。
无并行边的图每个超步至多 1 个节点，步数与旧版相同；并行图比「逐节点计」更宽。
`recursion_limit(n, g) = longest_path(n, g) + 6` 公式不变。

**为什么**：超步是执行单元，否则预算随分支数抖动，同一图在不同并行度下可跑步数不同。

**怎么改**：并行图按「超步数」估算预算；旧图不用改。

```diff
- max_steps = 3 * 3                  # 旧口径：按节点次数估
+ max_steps = recursion_limit(3, 3)  # 按超步；并行图 N 个分支合计 1 步
```

**受影响 API 层**：稳定（`graph`）。

### M12 · 并行可达节点不得有条件边

**改了什么**：构造 `GraphSpec` 时，fan-out 源本身以及从任一 fan-out 目标可达的节点不得出现
在 `conditional_edges`，否则 `GraphSpecError`。

**为什么**：并行超步里路由输入不完整，两个引擎的路由快照无法保证一致（#46 M1）。

**怎么改**：把路由放在 fan-out 之前，或让汇合节点直接写判定键、用静态边分流。

```diff
 spec = GraphSpec(
     entry="fan",
     nodes={"fan": fan_out, "a": gen_a, "b": gen_b, "join": join},
     parallel_edges={"fan": ("a", "b")},
-    conditional_edges={"a": route},   # GraphSpecError：a 从 fan-out 目标可达
 )
```

**受影响 API 层**：稳定（`graph`）。

### M13 · 超步末整份 state 校验（旧图可能从成功变 `StateValidationError`）

**改了什么**：每个超步合并后对整份 state 跑 `validate_state`（`limits` / `enums` /
`allowed_keys`；`phase` / `events` 等引擎自有键除外）。旧版校验初始 state 与节点写出的
partial，但不在每步 reducer 合并后重新校验整份 state。

**为什么**：reducer 累积后的结果同样可能超上限、越枚举或带未知键；不校验会静默产出非法 state。

**怎么改**：检查 reducer 累积的键：给足 `limits`、枚举只产出允许值；reducer 自己做有界截断。
失败时 `exc.state` 是超步开始前的 state。

```diff
- compiled = compile_graph(spec, max_steps=44, reducers=extract_reducers(MyState))
+ compiled = compile_graph(spec, max_steps=44, reducers=extract_reducers(MyState), limits={"log": 100})
```

```python
def bounded_add(old: list[str], new: list[str]) -> list[str]:
    return (old + new)[-100:]   # 有界 reducer：累积结果不越 limits["log"]
```

**受影响 API 层**：稳定（`graph`）。

### M14 · `frontier` / `frontier_source` 成为引擎保留键

**改了什么**：`ENGINE_OWNED_KEYS` 从 `phase` / `events` 扩为
`phase` / `events` / `frontier` / `frontier_source`。节点 partial 返回这些键会报错；
失败现场 `exc.state` 可能带 `frontier`（失败超步的节点名单）与 `frontier_source`
（产生该 frontier 的上一超步已执行节点 = 真实执行位置），每次 invoke 开始时清掉。

**为什么**：recover 需要知道失败超步并整批重放；只靠 `frontier` 反查源节点，在多个
fan-out 拥有相同目标集合时会选到从未执行的节点（审计 C01），所以失败现场直接记录
真实执行位置。

**怎么改**：业务 state 不要用 `frontier` / `frontier_source` 键；读 `exc.state` 时把它们
当引擎记账键。

```diff
- return {"frontier": compute_frontier(state)}
+ return {"work_frontier": compute_frontier(state)}
```

**并行的 recover 约束**：`resume --recover` 时，优先在 `frontier_source` 里找目标集合
恰好等于 `frontier` 的 fan-out 源（集合相等）：唯一命中则 `recover_phase` 改为该源、
整个失败超步重放（兄弟分支的写入已整批作废）。旧检查点没有 `frontier_source` 时退回
全图反查：唯一命中才允许自动恢复，**歧义抛 `RecoverRefusedError`**（不会猜）。找不到
可重放的源则回退为「只补失败节点」，兄弟分支的写入不重做。白名单
`recoverable_phases` 仍按失败节点（`phase`）判定，在替换之前。

重放的**全部副作用条件**（选择 recover 前逐条确认）：

1. 重放会再次执行 fan-out 源**和失败超步里的全部节点**，包括失败超步中已经执行成功的
   兄弟节点；它们的外部副作用（文件、网络请求、计数、通知、扣费）会重复发生，框架不去重。
2. 失败超步里已执行节点的 state 写入已整批作废，不会与重放结果合并；只有重放后的新写入生效。
3. 源节点与分支节点都必须**可重入 / 幂等**（用幂等键、先查后写、或在节点之外去重）。
   自动回退只发生在**找不到可重放源**时；一旦唯一识别出重放源就会重放整个超步，
   `replay_sources` 未授权时直接拒绝 recover，**不会**退回「只跑失败节点」。
   因此副作用不可安全重放时应当**放弃 recover**（先人工处理），而不是指望自动只补失败节点。
4. 回退路径（无可重放源）只跑失败节点：兄弟分支的写入不重做，下游 join 必须能接受不完整输入。
5. `recover_count` 与白名单按失败 phase 判定；entry gate 同时接受失败 phase 与重放目标
   （重放源可另行用 `replay_sources` 收紧）。

**受影响 API 层**：稳定（`graph` 的失败现场；`session` 的 `resume_thread` / recover 语义）；
保留键清单见 [02-graph](design/02-graph.md) §2。

### M15 · 异常层级统一（多继承分类标记）

**改了什么**：框架自有异常统一挂到根 `LoopGraphError` + 五个分类标记（多继承 mixin）：
`ConfigFailure` / `ExecutionFailure` / `ProtocolFailure` / `StorageFailure` /
`ExternalServiceFailure`。类名、第一基类、导入路径不变；完整映射见 design-freeze §3-D。

**为什么**：下游分诊只能靠互不相干的基类；根与分类让统一兜底、粗分诊同时成立。

**怎么改**：旧代码无需改动。要兜全部框架异常用 `LoopGraphError`（不要 `Exception`）；
精确捕获继续用原类名 / 原基类。

```diff
- except (ValueError, RuntimeError):     # 靠猜基类
+ except LoopGraphError:                 # 全部框架异常
      handle()
```

```diff
- except Exception:
+ except StorageFailure:                 # 只接存储 / 锁 / 会话 / 工件
      retry_later()
```

```python
from loop_graph_core.errors import LoopGraphError, StorageFailure
```

**受影响 API 层**：稳定与实验都涉及（异常分布在各模块）；承诺见 §3-D。

### M16 · mypy 类型检查进入 CI（开发侧）

**改了什么**：dev extra 加 `mypy==2.5.0`，`[tool.mypy]` 宽松起步（`check_untyped_defs` /
`ignore_missing_imports` / `warn_unused_ignores`，按 `python_version = "3.10"`），CI 的 lint
作业跑 `mypy src`（只查框架源码）。

**为什么**：类型错误挡在 CI，0.x 内逐步收紧。

**怎么改**：重装 dev extra；提交前跑 `mypy src`；新代码按 3.10 支持的最低语法写注解；
`# type: ignore` 必须有必要且不许失效。

```diff
- pytest -q
+ pytest -q; ruff check .; mypy src
```

**受影响 API 层**：开发侧，不涉及运行时 API。

### M17 · 覆盖率 70 硬门禁与单测 300s 超时（开发侧）

**改了什么**：`[tool.coverage.report] fail_under = 70`：pytest-cov 自动读取该配置，覆盖率低于
70% 的作业失败；`[tool.pytest.ini_options] timeout = 300` 加 dev extra 的 `pytest-timeout`：
单个测试超过 300s 记为失败（带用例名），而不是挂死整个 job。

**为什么**：覆盖率不倒退（0.3 线基线 71%，design-freeze §4）；挂死转为可取证的单测失败。

**怎么改**：重装 dev extra，本地按 CI 命令跑覆盖率；低于阈值先补测试，不要降阈值。

```bash
pip install -e ".[dev]"
python -m pytest -q --cov=loop_graph_core --cov-report=term-missing
```

- 只想看读数不触发门禁：加 `--cov-fail-under=0`。
- 无系统 `patch` 的环境：8 项补丁落地测试跳过，读数约 63%（design-freeze §4）→ 装好
  `patch` 可执行文件后重跑，不要为环境降阈值。
- 单测超时：临时放宽用 `pytest -q --timeout=600`；长期慢测试应优化而不是长期调大。

**受影响 API 层**：开发侧，不涉及运行时 API。

### M18 · `failure` 成为 state 里的恢复授权元数据（#47 C03）

**改了什么**：运行期失败时，`state["failure"] = {id, phase, error, recoverable, recover_count}`
与失败 state 一起原子提交；`failure.json` 增加 `id`，降级为纯诊断副本（写失败不影响恢复）。
`resume --recover` 按 state 元数据判定，且**严格校验**：键存在但形状/类型无效即拒绝；
只有键真正缺失（旧检查点）才回退 `failure.json`，且只接受旧格式记录（无 `id`）。
业务失败同样绑定新的 `failure`（`recoverable=false`），不继承旧的可恢复授权。

**为什么**：恢复入口曾强制要求诊断文件存在且 `recoverable=true`，诊断写失败会让恢复不可用。

**怎么改**：用 `allowed_keys` 限制键集的调用方需要允许 `failure` 键（与 `entry_mode` /
`recover_phase` 等会话键同等待遇）；读 `failure.json` 的下游代码应把它当诊断，不要作为授权来源。

```diff
- ALLOWED = {"thread_id", "entry_mode", "status", "phase", "events"}
+ ALLOWED = {"thread_id", "entry_mode", "status", "phase", "events", "failure"}
```

**受影响 API 层**：稳定（`session` 的恢复语义、`state.json` / `failure.json` 形状）。

### M19 · recover 双授权与 entry gate 的缺省口径（#47 C04 / G06）

**改了什么**：

- `resume_thread` 新增 `replay_sources: Collection[str] | None = None`：在「失败节点授权」
  （`recoverable_phases`）之外单独授权「重放源」；两项都在 session 入口一次性校验。
- `gate.entry_node` 的 `recoverable_phases` 缺省从 `()`（全拒绝）改为 `None`（不限制），
  与 `resume_thread` 的空白名单同口径；给定时对「重放目标」与失败元数据里的失败 phase
  任一命中即放行。

**为什么**：并行失败后 `recover_phase` 会被替换为 fan-out 源，只授权失败分支的调用方
会在 entry gate 被二次拒绝；两处白名单缺省语义相反也容易踩坑。

**怎么改**：依赖 entry 缺省「全拒绝」的下游显式传白名单；只想授权失败分支时无需再授权
重放源（`replay_sources=None`），要收紧时显式给集合。

```diff
- entry = partial(entry_node, runtime=runtime)                       # 旧：缺省全拒绝
+ entry = partial(entry_node, runtime=runtime, recoverable_phases=()) # 显式全拒绝
```

**受影响 API 层**：稳定（`session.resume_thread`、`gate.entry_node`）。

### M20 · 收尾快照失败会把线程标为 failed（#47 G04）

**改了什么**：成功 invoke 后写快照失败，不再留下「已跑完且可再次 resume」的状态：state 标
`failed` 并写入 `snapshot_error`（不可恢复）的失败元数据，重试不会重复执行业务节点。
若该标记也写不进 state（接近大小上限 / 磁盘错误），退到 `failure.json` 的 `snapshot_error`
封条：`approve` / `reject` / `recover` 一律拒绝；两条路都失败则显式上抛，不静默。
业务失败分支的快照异常不再覆盖原始业务异常。

**为什么**：旧行为下重试 `resume` 会从成功态再跑一遍业务节点。

**怎么改**：快照目录损坏时按失败处理：修复目录后不要盲目 resume；需要重跑时显式换新
thread 或人工清失败标记（会重复执行节点，先确认副作用）。

**受影响 API 层**：稳定（`session` 的失败分类新增 `snapshot_error`）。

### M21 · 入口校验不再检查引擎键（#47 G01）

**改了什么**：invoke 的初始 state 校验与超步后校验同口径：`phase` / `events` /
`frontier` / `frontier_source` 不参与 `allowed_keys` / `limits` / `enums`。

**为什么**：恢复时 state 自带 `phase` / `events`，旧口径下 `allowed_keys` 会把它当未知键，
resume 必失败。

**怎么改**：不要把引擎键列进 `allowed_keys` 来「绕过」；读 `state.json` 时它们由引擎维护。
超长 `events` 输入不再在入口报错，而是在首个超步后被环形截断。

**受影响 API 层**：稳定（`graph` 的入口校验）。

### M22 · thread_id 与路径段拒绝 Windows 保留名 / 结尾点（#48 G02 / S03）

**改了什么**：`validate_thread_id` 与 `safe_path` 统一拒绝 Windows 保留设备名
（`CON` / `PRN` / `AUX` / `NUL` / `COM1-9` / `LPT1-9`，含上标数字形式 `COM¹` 等与
`nul.txt` 这类带扩展名形式）与结尾点 / 空格，全平台生效（可移植性）。

**为什么**：Windows 上 `nul` 线程的锁永远拿不到、`CON` 指向控制台设备、`abc.` 与 `abc` 是
同一目录（已在本机复现）→ 锁与 state 串线、写入被丢弃。

**怎么改**：thread_id 与产物名不要用保留名或结尾点；改名（如 `nul` → `null-report`）。

```diff
- thread_dir(home, "nul")
+ thread_dir(home, "null-report")
```

**受影响 API 层**：稳定（`store` 的 `thread_id` / `safe_path` 规则）。

### M23 · 存储边界：替换重试、锁 deadline、注册表生命周期、durability 等级（#48 G03 / C02 / C06 / C07）

**改了什么**：

- `os.replace` 遇到 Windows 读句柄占用时做有界重试（约 1s，**只在 Windows**；POSIX 权限错误立即抛出）；
  最终失败包装为 `StoreError`（原异常在 `__cause__`，不再抛裸 `OSError`）；
- `thread_lock` 两阶段（进程内 mutex → OS 锁）共用一个 monotonic deadline：总等待 ≈ `timeout`；
  单次 mutex 等待的平台上限不切短总预算（分段等到 deadline）；
- 进程内 mutex 注册表按引用计数清理，十万级不同 thread_id 不累积内存；
- durability 分两级声明：文件 fsync + `os.replace` = 进程崩溃安全；目录 fsync（POSIX 成功时，
  含首次建线程目录的父目录）= 断电持久；失败/不支持时降级由 `store.fsync_dir` 观测信号暴露。

**为什么**：Windows 上一个正在读 state.json 的进程会让写者 `PermissionError`；锁等待会双倍；
常驻服务的注册表无界增长；持久性保证此前混在一起说。

**怎么改**：调用方无需改；捕获 `OSError` 处理 state 替换失败的代码改为捕获 `StoreError`
（`StoreError` 是 `RuntimeError`，不是 `OSError` 子类）。需要断电级持久性时在 POSIX 上部署。
路径安全的承诺边界：只拒绝访问开始前已存在的链接根（并发换链不在承诺内，见 02 §6）。

```diff
- except OSError as exc:
+ except StoreError as exc:
      ...
```

**受影响 API 层**：稳定（`store` 的异常类型与锁/deadline 语义）。

### M24 · 打包与发布治理（#50：P01 P02 P03 P04 T03 G16 G17）

**改了什么**：

- 开发线版本改为 `0.4.0.dev0`（不再与已发布 tag `v0.3.5` 同号）；release 在 tag 上强制
  `v<tag> == pyproject version == __version__ == 构建文件名`，不一致即失败。
- `full_demo` 改为**独立发行** `loop-graph-full-demo`（源码在 `examples/full_demo/`，
  仅仓库内安装、不发布到 PyPI），核心 wheel 不再包含它（G17）。
- 发布不再 `skip-existing`：同版本重复发布直接失败（P03）。
- release 增加 `verify` 作业（同一 tag 上跑 `pytest -q` + `ruff check .`），build/publish 依赖它（T03）。
- CI 增加 wheel 干净环境冒烟（P02）与 extras 安装矩阵（P04）；dev 依赖钉死版本；
  加 dependabot / CodeQL；release 产物生成 SBOM 与 provenance attestation（G16）。

**为什么**：开发线与已发布 tag 同号会误导版本判断；editable-only 的 CI 抓不住 wheel 缺文件；
发布流程不能继承未验证的提交；示例包不该塞给所有用户。

**怎么改**：

- 依赖示例的脚本 / 文档把 `full_demo` 的安装单独列出；用 wheel 安装的下游不会再拿到它。
- 发布流程：先去掉 `.devN` 后缀（改 pyproject 与 `__version__`），打 tag，等 verify 绿。

```diff
- pip install -e ".[dev]"
+ pip install -e ".[dev]" -e examples/full_demo
```

**受影响 API 层**：开发侧与发布流程（运行期 API 不变）。

### M25 · 测试与覆盖率治理（#51，开发侧）

**改了什么**：

- 模块级覆盖率下限（`[tool.loop-graph-core.coverage]`）+ `scripts/check-coverage.py`，CI 的
  coverage 作业执行（总门禁 `fail_under = 70` 保留）；
- `required(env)` 必跑用例标记（`tests/conftest.py`）：能力可用却被 skip 的用例会让整个会话失败；
- CI 生成 JUnit XML，`scripts/skip-report.py` 按 job 汇总 skip 类别；
- 新增 `test-cdp` 作业；夜间扩展矩阵（`.github/workflows/nightly.yml`：Ubuntu 3.11/3.14、
  Windows 3.12 的 LangGraph parity）。

**为什么**：总覆盖率门禁挡不住单模块低覆盖率（toolkit/repo 曾 29%）；skip 会让 CI 静默少跑；
LangGraph 此前只在单平台单版本验证。

**怎么改**：新增关键模块时在 `[tool.loop-graph-core.coverage]` 登记下限；给必须真跑的用例加
`@pytest.mark.required("<能力>")`；本地覆盖率改为输出 `coverage.json` 再跑检查脚本。

```bash
python -m pytest -q --cov=loop_graph_core --cov-report=json:coverage.json
python scripts/check-coverage.py coverage.json
```

**受影响 API 层**：开发侧，不涉及运行时 API。

### M26 · 子进程与数据边界（#49：C05 S01 G08 G09 G10 G11）

**改了什么**：

- 新增共享受控执行器 `loop_graph_core._process`：总截止时间、有界输出（边读边截尾，
  不先无界缓冲）、进程树清理（Windows `taskkill /T`、POSIX 独立会话 + `killpg`）；
  `toolkit.process.run_cmd`、`provider_login`、`subscription` 共用（S01）。
- `run_cmd` 永不抛未分类异常：非法命令 / cwd（含 NUL、cwd 不是目录）→ `(127, 说明)`，
  超时 → `(124, 说明)`；旧版嵌入 NUL 会抛裸 `ValueError`（C05）。
- 各摄取路径加流式上限：SSE 单事件、DAP 头 / 正文、CDP 消息与事件队列、登录输出捕获（G08）。
- `subscription` 的 CLI 兜底：请求体上限（超长拒绝并提示 HTTP 通道）、有界输出、按 stderr
  特征区分瞬时/永久、同一实例内登录检查只探测一次（G09）。
- 注入的 `env` 是**覆盖项**：子进程环境 = `os.environ ⊕ env`（`provider_login` /
  `subscription`，G10）；命令解析仍只看传入的 `env`。
- `chat_from_env(env=...)` 的全部配置都读该 env；显式设置但非法的 LLM 配置抛
  `LLMConfigError`，不再静默回落（G11）。

**为什么**：通用命令执行器缺资源边界；多处先无界缓冲再检查上限；CLI 兜底与 HTTP 通道
契约不一致；注入 env 被当成完整环境；部分配置读错来源且非法值被静默忽略。

**怎么改**：依赖 `run_cmd` 的调用方按 `(退出码, 输出)` 处理 124/127（不再捕获 `ValueError`）；
传 `env` 的调用方按「覆盖项」理解（需要隔离时传完整环境）；
`LOOP_LLM_*` 配置非法会显式报错，先修正环境变量。

```diff
- try:
-     code, output = run_cmd(cmd)
- except ValueError as exc:   # 旧：嵌入 NUL 的裸异常
-     ...
+ code, output = run_cmd(cmd)  # 非法输入折算为 127，超时为 124
```

**受影响 API 层**：稳定（`toolkit.process.run_cmd` 的错误模型）、实验（`llm` 配置、
`provider_login` / `subscription` 的子进程细节）。

### M27 · 小修集合（#53：G05 G07 G12 G13 G14 S02）

**改了什么**：

- `revert_patch` 增加漂移检测（G05）：备份清单在**全部 apply 后处理（含 chmod）完成之后**
  原子回写 apply 后的 sha256 / mode；清单回写失败即 fail closed（撤销已落地写入并报错）。
  revert（含 dry-run）与失败回滚在目标被外部修改时默认拒绝，`force=True` 显式越过；
  旧清单没有 apply 后基准，仍可恢复但无法检测漂移（兼容口径）；
- `DagSpec.from_dict` 拒绝未知顶层键与节点键（G13）；
- `OpenAICompatLLM` / `AnthropicLLM` 的 `api_key` 改为私有槽位 + 只读 property
  （`__slots__`：不进 `__dict__`；`__getstate__` 剥离：pickle 不带出）（G14 / M3）；
- `decision` 解析把超深嵌套的 `RecursionError` 转成 `DecisionError`（G12）；
- `failure.json` 的 `traceback` 字段改为安全摘要（类型 + 位置 + 脱敏短消息），观测适配器的
  `record_error` 只收到安全视图（M4）；
- 文档补数据分类与日志口径三档（S02，03-interfaces §4.1）。

**为什么**：apply 后的外部修改会被静默覆盖；DAG 拼写错误被静默忽略；凭据是普通属性；深嵌套
JSON 会逃出决策错误模型；诊断与观测可能把完整 prompt 落盘。

**怎么改**：`revert_patch` 在 apply 之后有人改过目标时会拒绝，确认可以覆盖后再传
`force=True`；DAG 规格去掉未知键；`llm.api_key` 仍可读（但 repr / pickle 不带出）；
`failure.json.traceback` 现在是摘要而不是完整堆栈（定位靠最内层文件:行号与短消息）。

```diff
- revert_patch(repo, backup_root=root, dry_run=False, allow_write=True)
+ revert_patch(repo, backup_root=root, dry_run=False, allow_write=True, force=True)  # 确认可覆盖时
```

**受影响 API 层**：实验（`toolkit.apply` 的 revert、`graph.dag` 的解析、`llm` transport 属性）。

## 0.5 → 0.6【下一 minor，未发布】

### M28 · 0.6 托管网关示例与 ADR（#69 / #43，无公共 API 变更）

**改了什么**：新增 `examples/managed_gateway/`（纯标准库最小网关 + 客户端示例）与
`docs/design/17-managed-gateway-adr.md`；核心运行时代码与公共 API 未改动。

**为什么**：大众产品用户没有供应商订阅、也不应接触 key（#69）；同时给服务化（#43）留最小原型。

**怎么改**：下游无需改代码。产品化部署时客户端继续用现有 `openai-compatible` provider，把
`base_url` 指向自有网关、`api_key` 用产品 token；供应商 key / 订阅只在网关服务端配置
（详见 ADR 17 与示例 README）。

```diff
- # 不要把供应商 key 下发到客户端
+ # 客户端：OpenAICompatLLM(base_url="https://<gateway>/v1", api_key="<product token>", ...)
+ # 服务端网关：持有可选 UPSTREAM_API_KEY（订阅登录态上游为后续设计，本原型仅支持 UPSTREAM_BASE_URL + 可选 UPSTREAM_API_KEY）
```

**受影响 API 层**：无（仅示例与文档）。

### M29 · 0.6 多租户隔离原语（#44，无破坏性变更）

**改了什么**：新增 `store.validate_tenant_id` / `store.tenant_app_dir`（并在包根
`loop_graph_core` 导出）与 `TenantIdError`（`ValueError` + `StorageFailure`），配套
`docs/design/18-multi-tenant-adr.md`。`tenant_app_dir(app_dir, tenant_id=None)` 在
`tenant_id=None` 时原样返回 `app_dir`；给定租户时返回 `<app_dir>/tenants/<tenant_id>`，
作为 `app_dir` 传给现有 `threads_root` / `thread_dir` / `repo_lock_dir` / `session` 入口
即得到租户隔离的线程目录、锁与产物。现有存储 API 签名、默认布局与行为不变。
`validate_tenant_id` 只接受小写 ASCII：`^[a-z0-9][a-z0-9._-]{0,63}$`，拒绝 `Acme` 等
大写（大小写不敏感文件系统上会与 `acme` 别名共享）；`thread_dir` / `repo_lock_dir` 共用
`_safe_app_dir_root`，拒绝 `app_dir` 绝对路径 / `..` / 符号链接 / 逃逸。

**为什么**：服务化 / 托管网关（#43 / #69）需要按租户隔离存储命名空间，避免同 `thread_id`
串线；框架只提供隔离原语与格式校验，不做认证。

**怎么改**：下游无需改代码；多租户服务在**服务端鉴权后的可信上下文**里取 `tenant_id`，
经 `tenant_app_dir` 生成 scoped `app_dir` 并统一传给所有存储 / 会话入口。不要从客户端
请求参数直接取 `tenant_id`（越权）；非法 `tenant_id` 会抛 `TenantIdError`。

```diff
- directory = thread_dir(home, thread_id, app_dir)
+ scoped = tenant_app_dir(app_dir, tenant_id=tenant_id)   # tenant_id 来自鉴权上下文
+ directory = thread_dir(home, thread_id, scoped)
```

**受影响 API 层**：稳定（`store` 新增两个入口与一个异常；现有符号无变化）。

## 弃用流程

> 策略来源：design-freeze §3-C「弃用策略」与 §5「变更纪律」：0.x 内不静默删除；
> 先记录，再保留至少一个 minor 版本。

### 步骤

1. **标记**：代码内 `warnings.warn("... 将在 0.x 移除，改用 ...", DeprecationWarning, stacklevel=2)`；
   docstring 写明替代方案与计划移除版本。
2. **记录**（三处都是必需，缺一不可）：design-freeze 登记（符号 / 替代 / 首次公告版本 /
   最早删除版本）+ CHANGELOG `### Deprecated`（同字段）+ 本迁移指南一条（四段格式）。
3. **保留**：至少跨一个 minor 版本；期间行为不变，只发 warning。
4. **删除**：下一个 minor 起移除，CHANGELOG `### Removed`，迁移指南补上替代方案。

版本示例：稳定 API `foo` 在 **0.4.0** 首次公告（warning + docstring + 三处记录），最早在
**0.5.0** 删除（至少保留一个 minor）；0.4.x 补丁版本只修 bug，不提前删除。

`DeprecationWarning` 默认在 `__main__` 之外不显示，所以 docstring、CHANGELOG 与迁移指南才是
可发现渠道；测试必须主动断言 warning。

### 检查清单

- [ ] 代码内 `DeprecationWarning`，带 `stacklevel=2`，消息含替代方案与计划移除版本
- [ ] docstring 标注 deprecated（替代方案 + 移除版本）
- [ ] design-freeze 已登记（符号 / 替代 / 首次公告版本 / 最早删除版本）
- [ ] CHANGELOG `### Deprecated` 记录（版本 / 符号 / 替代 / 计划移除）
- [ ] 迁移指南条目（改了什么 / 为什么 / 怎么改 / 受影响 API 层）
- [ ] 引入与移除至少隔一个 minor（版本号同时写在 design-freeze、CHANGELOG 与代码消息里）
- [ ] 测试用 `pytest.warns(DeprecationWarning)` 锁定 warning，旧行为的测试仍然绿
- [ ] 移除时：CHANGELOG `### Removed` + 全仓 grep 无残留引用

### 当前在途弃用

无（0.4 线，2026-12-22 核对：`rg -n "DeprecationWarning" src/` 零匹配）。

## M30（0.7.0.dev0，#54）

- 新增 `docs/design/19-persistence-side-effects-adr.md`（持久化 schema 演进策略、兼容矩阵、外部副作用至少一次/幂等键语义）。
- 新增 `scripts/drill_side_effects.py` 与读数 `docs/design/19-side-effects-drill.json`（崩溃窗口/重放幂等/损坏拒绝演练）。
- 无破坏性 API 变更；未引入 state 信封强制迁移（后续按 ADR 实施 v0->v1）。

## M31（0.7.0.dev0，#71 / 迭代 34）

### M31 · 持久化对象引入 schema_version 信封（v0 兼容，v1 写入）

**改了什么**：`store.SCHEMA_VERSION = 1`；以下落盘对象改为 v1 信封，公共 API 签名与
返回的业务形状不变（`load_*` 解包 `payload` / `items`）：

| 对象 | 路径 | v1 形状（kind） |
|---|---|---|
| state | `<thread>/state.json` | `{"schema_version":1,"kind":"state","payload":{...}}` |
| failure | `<thread>/failure.json` | `{"schema_version":1,"kind":"failure","payload":{...}}` |
| 快照 state | `iterations/<n>/state.json` | `{"schema_version":1,"kind":"snapshot_state","payload":{...}}` |
| 快照 diff | `iterations/<n>/diff.json` | `{"schema_version":1,"kind":"snapshot_diff","payload":{...}}` |
| 当前指针 | `iterations/current.json` | `{"schema_version":1,"kind":"current","payload":{"n":1}}` |
| 快照索引 | `iterations/history.json` | `{"schema_version":1,"kind":"history","items":[...]}` |

读取兼容 v0（无 `schema_version` 字段的裸对象 / 裸 list）；读到 v0 不回写、不就地迁移，
下一次正常 `save_*` 才写 v1。**信封判别规则**：带 `schema_version` 的对象仅当 `kind`
属于已知框架信封 kind（`state` / `failure` / `snapshot_state` / `snapshot_diff` /
`current` / `history`）或含 `payload` / `items` 时才判为信封。因此旧业务 state
`{"schema_version": 7, "kind": "report"}` 仍按 v0 读取；而 `{"schema_version": 7,
"payload": "x"}`、`{"schema_version": 7, "items": [1]}` 或 `{"schema_version": 1,
"kind": "state"}`（已知信封 kind 缺 payload）按信封处理并因版本/kind/缺字段拒绝。
**保留键冲突后果**：仅当业务 state 同时含 `schema_version` 且满足以下之一时才按信封
解释（版本不符、kind 不符或载荷形状错误 → `StoreError`）：`kind` 属于已知框架信封
kind，或含 `payload` / `items` 正文字段。旧业务 state `{"schema_version": 7,
"kind": "report"}` 仍按 v0 可读；但业务 state 若使用已知框架 kind 或 `payload` /
`items` 组合，必须在升级前迁移（改名避开保留键）。未知或未来高版本（如 999）、非法版本
（0/负数/非整数/布尔）、`kind` 不符、缺 `payload`/`items`、载荷形状或语义错误（如
`current` 的 `n` 非正整数、`history` 的 item 非对象）、损坏 JSON → 抛 `StoreError`
明确失败并保留原文件（不静默清空）；无效 UTF-8 同样包装为 `StoreError`。覆盖写入
已有版本化文件时也执行同一信封与完整载荷校验，未知高版本/坏载荷/损坏原文件不会被
替换；中断事务失败时保留 `.pending.json`。`gate.json` / `.pending.json` /
`artifacts.json` 等其它原子 JSON 不在本轮信封范围。

**为什么**：state/history/current/snapshot/failure 此前无显式格式版本，破坏性演进时
旧读取方无法显式拒绝新格式，也无法声明旧格式兼容边界（ADR 19 §2 缺口）。

**怎么改**：
- 下游不要直接 `json.loads` 这些文件；统一走 `load_state` / `load_failure` /
  `load_history` / `load_snapshot` / `current_snapshot`。若确有外部脚本读裸文件，
  需判断 `schema_version` 并按 `payload`（history 为 `items`）取值，同时保留 v0 分支。
- 旧版框架（0.6 及之前）无法读取 v1 信封文件；升级前先升级读侧，不要降级写。
- 自查业务 state 是否踩到保留键冲突（`schema_version` 同时配已知框架信封 kind，或配
  `payload` / `items`）；命中者先改名迁移，再写入 v1 信封。
- 不要手工把未知高版本的 `schema_version` 改低；请升级框架或人工迁移。
- 兼容矩阵与落盘细节见 `docs/design/19-persistence-side-effects-adr.md` §8 与
  `tests/test_persistence_schema.py`。

**受影响 API 层**：稳定（`store` 的落盘格式；函数签名与返回业务形状不变）。

## M32（0.8.0.dev0，#72 / 迭代 35）

### M32 · 插件系统为新增能力（无破坏性变更）

**改了什么**：新增插件系统方案 `docs/design/21-plugin-system-adr.md`（方案阶段，实现随后按
ADR 落地）。v1只开一个扩展点`node_factory`：插件在`plugin.py`里用
`PLUGIN = Plugin(name, version, api_version="1", nodes={...})`或`@plugin_node("name")`声明具名节点工厂，
注入`NodeRegistry`/DAG`build_graph`。新增模块级CLI`python -m loop_graph_core.plugins <cmd>`
（`init/validate/inspect/list/enable/disable/reload/status/test/watch`），统一`--json`、沿用0/1退出码、
提出稳定`error.code`枚举（`USAGE/PATH_ESCAPE/INTEGRITY/API_VERSION/VALIDATION/NOT_FOUND/DISABLED/RELOAD_FAILED/SUPERSEDED`，按优先级取唯一值）。
默认禁用未知插件：只有`<home>/<app_dir>/plugins.json` allowlist中显式`enabled`且`path`+`sha256`匹配的
插件才加载；漂移即拒绝，需要`--refresh`重新启用。`inspect`/常规发现只读静态metadata，`validate`与`enable`
是显式授权的动态执行（从读一次的pinned bytes编译执行顶层代码）。新增`NodeRegistry.snapshot()`与
`PluginManager.compose_registry()`做构图原子快照，`build_graph`/`compile_graph`签名不变。新增
`PluginError(LoopGraphError)`异常层级与`safe_count`/`safe_observe`/`span`观测点。
插件API签名冻结并通过原型验收后为v1稳定面，后续只增扩展点与可选字段。

**为什么**：下游需要在不改核心、不重启宿主进程的前提下扩展节点能力，同时要守住ADR 20兼容契约与
默认禁用未知代码的安全基线。v1采用受信进程内加载，明确无沙箱，不宣称沙箱安全；生产需人工审阅、
签名或容器隔离。

**怎么改**：
- 现有`loop_graph_core.cli`契约、存储格式、`GraphSpec`语义与其他公共API一律不变，下游无需改代码。
- 要做插件：`python -m loop_graph_core.plugins init <name> --path <dir>`生成骨架，写完用
  `validate <path>`校验，`enable <name> --path <path>`登记allowlist并固化哈希后再加载。
- 热插拔生效路径仅宿主进程内`PluginManager` API：CLI`enable/disable/reload`只改磁盘allowlist与pinned
  hash，宿主调用`manager.sync_from_disk()`或有界`manager.watch()`后生效，CLI不替换运行中宿主的内存代际。
- 热插拔行为：`reload`锁外加载校验后提交时若`state_version`已变则丢弃新代际并返回`SUPERSEDED`（最后提交者胜）；
  失败保留旧代际并进`rolled_back`，错误码按根因优先返回（坏`api_version`→`API_VERSION`，声明显式/语法类→`VALIDATION`，
  `RELOAD_FAILED`仅用于无法归因的宿主同步失败）；`disable`后新构图查找抛`PluginDisabledError`
  （`DISABLED`），已编译/运行中的图继续持有旧代际`NodeFn`，不中断线程。状态机、信任边界与兼容矩阵见
  `docs/design/21-plugin-system-adr.md`。
- 升级插件`api_version`必须是精确字符串`"1"`；缺失或更高版本按`API_VERSION`拒绝，不要靠改manifest绕过。
  manifest不允许`sha256`字段（出现即`VALIDATION`）；权威哈希只由allowlist记录，覆盖`plugin.py`+可选`plugin.toml`原始字节。
  CLI`plugin watch`只观察磁盘不执行插件代码，宿主`manager.watch()`才会执行同步。

**受影响 API 层**：新增（`plugins`模块与`PluginError`为新增；现有稳定/实验API无变更）。

## M33（0.8.0.dev0，治理新增）

### M33 — 功能/demo 同步规则（D16）与首个兑现：`plugin demo`

**变更什么**：落地新项目规则「修改、新增框架功能后同步更新 demo，当作测试验证」（design-freeze D16）。
- 新增 `examples/full_demo` 子命令 `plugin demo`：在临时 home 内自包含演示最小单文件插件
  （`demo_echo`，v1 输出 `hi:v1`）→ `PluginManager.enable` 构图 → 改写 v2 时 pinned 哈希门禁
  拒绝（`PluginIntegrityError`/`INTEGRITY`）→ 显式 refresh 后 `reload` 热插拔（旧已编译图仍输出
  `hi:v1`，新构图输出 `hi:v2`）→ `disable`（旧图仍可用，新构图 `resolve` 抛
  `PluginDisabledError`/`DISABLED`）。总剧本 `demo` 增加 `plugin demo` 步骤。
- 新增 `examples/full_demo/DEMO_COVERAGE.json` 覆盖清单与 `scripts/check-demo-sync.py` 纯静态门禁：
  精确文件路径覆盖 `src/loop_graph_core` 全部公开 `.py`（含包 `__init__.py`，发现集合 == 登记集合），
  校验 demo 完整命令路径（full_demo / 插件 CLI / 脚本开关）与 `test_selector` 指向的测试函数存在；
  修改已有公开能力的 demo/测试同步由 main 验收 + Codex 对抗 + 总剧本覆盖元测试保证；
  CI `lint` 与 release `verify` 均执行。
- 新增 `tests/test_demo_sync.py`（含未覆盖假模块反例）与 `tests/test_full_demo.py` 中的 `plugin demo` 断言。

**为什么**：框架公开能力改动若没有同步 demo 与测试，下游只能读源码猜测行为；把 demo 当验收证据
并门禁化，避免「代码改了、示例漂移、文档过期」。同时 `plugin demo` 作为插件系统（M32）的首个
可执行验收样例，覆盖热插拔与停用的关键契约。

**影响范围**：**仅约束本框架仓 `loop-graph-core` 内对框架源码/示例的改动**；下游业务仓或独立新工程
按需自行决定，不受本门禁约束（CI/release 只在本仓执行，不修改任何下游仓）。

**兼容性**：纯治理新增 + 示例/工具/测试新增，**无破坏性变更**；公共 API、存储格式、CLI 既有契约不变。

## M34（0.9.0.dev0）插件任务编排 PPT 示例（#75）

> 插件路线补充：#78/#77/#76 规划为兼容增量（不破坏现有 node_factory）。下游 AI 会话执行迁移时按 [plugins-migration.md](plugins-migration.md) 的硬约束操作。


### M34 新增：`ppt demo`（插件定制任务编排）

**改了什么**：在 `examples/full_demo` 新增 `ppt demo`（`commands/ppt.py`），演示用 `loop_graph_core.plugins` 的 `node_factory` 扩展点做“任务编排”定制：
- 单文件插件注册 `ppt_outline / ppt_slides / ppt_export` 三个节点；DAG 形状 `entry(outline) -> slides -> export(terminal)`，`export` 通过 `node.params` 读取 `theme/output_name`。
- `PluginManager.enable(...) -> compose_registry() -> build_graph() -> compile_graph(...).invoke(...)` 产出结构化 JSON 与可读 Markdown 幻灯片产物（`artifact_path` / `slide_count` / `theme`）。
- 热插拔演示：改写插件主题策略（v1 `blue-v1` -> v2 `sunset-v2`），第二个 manager `enable(..., refresh=True)` 刷新 allowlist pinned hash 后，原 manager `reload()` 切换活动代际；断言旧已编译图仍产出 v1、新构图产出 v2（`old_graph_preserved=true`，`hotplug_ok=true`）。
- 总剧本 `demo` 纳入 `ppt demo` 步骤；`DEMO_COVERAGE.json` 新增 `plugins-task-orchestration` 映射（同插件模块集，精确登记 `ppt` 命令/测试/示例文件）。
- `tests/test_full_demo.py` 新增 `test_ppt_demo_plugin_task_orchestration`，并把 `ppt demo` 纳入 `DEMO_STEPS` / 总剧本断言。

**影响范围**：仅本框架仓（examples/tests/docs）；不改 `src/loop_graph_core` 公共 API、不改存储格式、不改 CLI 全局约束。

**兼容性**：纯新增示例与测试，**不破坏兼容**。

## M35（0.10.0.dev0，#78 / #77 / #76 / 迭代 38）

### M35 · 通用插件系统基础 + node_factory 迁移 + 声明式节点插件

**改了什么**：
- **#78 通用插件系统基础**：新增 `loop_graph_core/plugins/loader.py`：`PluginLoader` 协议（`format_id` / `can_load` / `read_pinned` / `inspect` / `load`）、`LoadedPlugin`、内置 `PythonPluginLoader` / `DeclarativePluginLoader`、`default_loaders()`、`loader_for_format()`、`detect_plugin_format()` / `detect_loader()`。`PinnedPlugin` 增量扩展 `format` / `files` / `entry_file`（旧字段与默认行为不变）；`PluginInfo` 增量 `format` 字段（默认 `"python"`）；`PluginManager.__init__` 增可选关键字参数 `loaders`（默认内置两者）。allowlist 条目增量可选 `format` 字段，旧 `{"version":1,"enabled":{name:{"path","sha256"}}}` 完全兼容。
- **#77 node_factory 迁移**：`manifest.py` 的 Python 读取/静态分析/动态执行逻辑由 `PythonPluginLoader` 承载；`PluginManager` 的 `inspect_path` / `validate_path` / `enable` / `reload` / `sync_from_disk` 通过 loader 分派格式，不再硬编码 Python 文件；`read_pinned_raw` / `read_pinned_plugin` / `inspect_pinned` 按 pinned 格式分派。公共 API 签名、默认行为、CLI 命令/JSON/0-1 退出码/9 个错误码、allowlist/sha256/热插拔/旧图保留语义全部保持。
- **#76 声明式节点插件**：新增 `loop_graph_core/plugins/declarative.py`。插件目录含 `plugin.yaml` 或 `plugin.json`（必须有且只有一个）+ 可选模板文件；顶层字段 `name/version/api_version/extension_points/nodes/permissions`；节点 kind 白名单 `template` / `prompt` / `map` / `if`；`template`/`prompt` 支持内联 `template` 或同包 `template_file`（Markdown 等），`prompt` 可写 `output` 与 `messages_output` 供下游使用；`map` 按安全状态路径复制字段；`if` 只支持白名单操作符 `== != in exists and or not` 并可写 `then`/`else` 选择值或布尔值。模板占位符只允许安全状态路径 `{{key}}` / `{{a.b}}`（拒绝 `{% %}`、函数/属性/算术表达式）。禁止任意代码执行/动态 import/eval；未知字段/kind/未声明文件引用 -> `VALIDATION`，路径逃逸/符号链接 -> `PATH_ESCAPE`，内容漂移 -> `INTEGRITY`。内容哈希覆盖 manifest 与全部被引用的模板文件原始字节（按相对路径排序+长度前缀，复用 ADR 21 §5.3 算法）。
- **CLI**：`list` 发现候选同时识别 `plugin.yaml` / `plugin.json`（文件或目录）；`test` 的隔离 staging 写入 pinned 的全部声明文件；`inspect`/`validate`/`enable`/`status`/`reload`/`disable`/`watch` 对声明式插件与 Python 插件一视同仁；无新增命令/退出码/错误码。
- **文档与门禁**：更新 `docs/plugins.md`、`docs/handbook/02-develop-plugin.md`、`docs/plugins-migration.md`；`examples/full_demo/DEMO_COVERAGE.json` 登记新增公开模块 `plugins/loader.py`、`plugins/declarative.py`。新增 `tests/test_plugins_declarative.py`（loader registry / 声明式全 kind / 全生命周期 / CLI / 热插拔旧图保留 / 恶意表达式与未知 kind 拒绝）。

**为什么**：插件路线要求在不破坏现有 Python `node_factory` 插件与 ADR 20 契约的前提下，把插件加载能力抽象为通用扩展点，并新增不执行代码、可安全审阅的声明式节点插件，降低非 Python 场景的插件编写门槛。

**怎么改**：
- 下游既有 Python 插件与 `Plugin`/`plugin_node`/`PluginManager`/CLI 调用**无需任何修改**；旧 allowlist 文件无需迁移。
- 新增声明式插件时写 `plugin.yaml`/`plugin.json`，用既有 CLI 同样 `inspect/validate/enable/test/reload/disable/watch`；模板文件变更同样需要 `reload --refresh` 固化哈希。
- 下游不要依赖 `loop_graph_core.plugins.*` 私有内部；自定义 loader 通过 `PluginLoader` 协议与 `PluginManager(..., loaders=[...])` 注入。
- 声明式插件明确不执行代码、不做沙箱之外的承诺；权限模型仍仅作元数据回显。

**受影响 API 层**：新增（`plugins.loader`、`plugins.declarative` 与增量字段/导出）；现有 Python 插件公共 API、CLI 契约、存储格式、错误码语义无破坏性变更。
