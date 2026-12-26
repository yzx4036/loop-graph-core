# Verdict: adjust

ADR 20 **没有被当前插件方案直接违反**：新增 `plugins` 模块和继承 `LoopGraphError` 的异常属于兼容新增。风险在于 ADR 21 把尚未完全定义的 API 宣告为稳定面，也没有说明接入插件时如何保持现有 `NodeRegistry` / `build_graph` 行为不变。

**建议修订 ADR 21 后再进入实现**。目前热插拔承诺缺少同进程控制路径、构图快照和并发迁移的闭环；默认禁用、路径校验和 CLI 机器契约也有未定义或互相冲突之处。

## Findings

1. **P1 — 默认禁用的边界与预启用校验顺序不一致**  
   **位置：** [ADR 21 §4.1、§4.2、§5.2](<E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:80>)，尤其是 95、114、117、186 行。  
   **问题与证据：** `validate` 要检查 `PLUGIN` 对象及节点工厂是否可调用，`enable` 又规定先 validate、后写入 allowlist。若校验通过导入插件完成，任意顶层代码会在 allowlist 授权前执行；若校验完全静态，则文档没有说明如何验证动态声明的实际值和可调用性。因此“allowlist 外不执行任何 import”与当前校验流程无法同时保证。  
   **建议修法：** 明确 `validate` 是静态受限检查还是会执行代码；若会执行，应明确它与 `enable` 都是执行不可信代码的显式操作，并把“默认禁用”限定为宿主运行时发现流程。更稳妥的顺序是先以静态方式校验，再固定哈希和路径，再导入；动态执行只能在已明确授权后发生。  
   **验证方式：** 用顶层带可观察副作用的插件分别调用 `validate` 和 `enable`，确认执行时点符合文档；同时测试未知插件在宿主常规发现和加载路径上从不被导入。

2. **P1 — `entry` 路径和哈希的完整性边界不够明确**  
   **位置：** [ADR 21 §4.2、§5.1–5.2](<E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:91>)。  
   **问题与证据：** 文档只写拒绝绝对路径、`..` 和逃逸，没有明确拒绝符号链接、如何处理 Windows 路径形式、如何解析最终路径，也没定义目录插件的 SHA-256 覆盖范围。目录允许其他文件，而插件可以导入这些文件；如果哈希只覆盖 `plugin.py`，辅助模块变动不会被检测。若先算哈希再导入，也存在文件在两步之间被替换的竞态。manifest 的 `sha256` 又是可选字段。  
   **建议修法：** 定义统一的规范化路径规则：以插件根目录解析并拒绝所有符号链接组件；明确单文件和目录插件分别哈希哪些字节、如何排序和编码；导入必须使用与校验同一份内容，避免校验与执行之间的替换。还要说明 manifest 哈希与 allowlist 哈希冲突时谁是权威值。  
   **验证方式：** 覆盖 symlink 指向根外、Windows 盘符/UNC/反斜杠、目录辅助模块漂移、manifest 哈希不符，以及哈希后替换 entry 的竞态。

3. **P1 — “不绕过 store 锁与 safe_path”不是进程内插件可保证的约束**  
   **位置：** [ADR 21 §3.1、§5.3](<E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:40>)。  
   **问题与证据：** §5.3 明确插件与宿主同权限、无沙箱、不限制文件访问；但 §3.1 又称插件节点不绕过线程锁和 `safe_path`。普通 Python 插件可以导入 `os`、`store` 或其他模块，自行访问文件系统，框架不给它内部句柄并不能阻止这一点。  
   **建议修法：** 把“不得绕过锁和路径守卫”改成受信插件作者的约定，而不是框架保证；明确 `safe_path` 只约束核心存储入口。若要强制该约束，必须改变执行边界，当前进程内模型做不到。`inspect` 的“权限清单”也应改为插件声明的元数据，不能暗示框架发现或实施了权限限制。  
   **验证方式：** 文档审查确认安全声明与无沙箱模型一致；若保留“保证”措辞，则必须给出实际隔离机制及越权测试。

4. **P1 — 独立 CLI 没有办法切换另一个宿主进程的活动代际**  
   **位置：** [ADR 21 §1、§7](<E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:9>)，尤其是 18、181–194 行。  
   **问题与证据：** `python -m loop_graph_core.plugins reload/disable` 是单独启动并退出的进程；文档只定义进程内 manager 锁和代际指针，没有定义 IPC、宿主侧轮询器或嵌入式 API 控制入口。单独 CLI 进程改 allowlist，不能替正在运行的宿主替换内存中的指针。因此“无需重启宿主”的承诺与 CLI 操作路径之间缺少连接。  
   **建议修法：** 定义唯一控制路径：例如宿主进程内调用的 manager API，或明确的 IPC 控制面。CLI 若只改磁盘配置，应明确其效果是“下次宿主加载生效”，不能称为对现存宿主热插拔。同步定义多宿主进程时的状态和控制范围。  
   **验证方式：** 启动宿主后从另一进程执行 reload/disable，验证宿主新建图确实切换；若设计为 API-only，则验证同进程调用有效，并明确 CLI 不提供即时切换。

5. **P1 — 构图没有原子代际快照，可能混用新旧工厂**  
   **位置：** [ADR 21 §6.2–6.3](<E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:160>)；现有 [dag.py](<E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/graph/dag.py:558>)、[spec.py](<E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/graph/spec.py:31>)、[minigraph_engine.py](<E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/graph/minigraph_engine.py:203>)。  
   **问题与证据：** 现有 `build_graph` 对 DAG 中每个节点逐个调用 `registry.resolve(node.type)`；ADR 没规定它在构图开始时固定哪一代 manager 快照。reload 或 disable 若发生在两个节点解析之间，单张图可能混用代际，或构图中途因停用而失败。`GraphSpec(frozen=True)` 是浅冻结，传入的 `nodes` 映射仍可能可变；minigraph 执行时会从 `spec.nodes[name]` 再取函数，并不在编译时复制成独立函数表。  
   **建议修法：** 增加构图快照步骤：开始构图时一次性取得不可变 registry/generation 快照，再用它构造整张图；编译时复制并冻结节点映射，保证 `CompiledGraph` 固定调用集合。明确图如何持有代际生命周期引用。  
   **验证方式：** 在构图解析多个节点时用屏障并发 reload/disable，确认图只得到一代或整体失败；构图后替换源映射，再验证已编译图仍调用原函数。

6. **P1 — reload 与 disable 并发时，旧 reload 可能把插件重新启用**  
   **位置：** [ADR 21 §6.2–6.4](<E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:162>)。  
   **问题与证据：** reload 的 import/validate 明确在锁外进行；“单飞”只约束 reload，没有约束 disable。若 reload 开始后 disable 将状态置为 `disabled`，随后 reload 成功仍按“切换成功”写回 `enabled`，disable 就被旧操作覆盖。  
   **建议修法：** 每次生命周期操作使用状态代际号/操作 token；reload 提交时在锁内比较启动时状态和版本，发现已被 disable 或 supersede 就丢弃结果。明确并发命令是等待、失败还是按顺序生效。  
   **验证方式：** 用屏障让 reload 暂停在校验后、提交前，执行 disable，再放行 reload；断言最终状态符合明确的优先级规则，且没有错误地重新启用。

7. **P2 — 旧代际隔离和 unload 的实现条件没有定义**  
   **位置：** [ADR 21 §4.1、§6.2–6.3](<E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:80>)。  
   **问题与证据：** 文档承诺“不可变代际”和旧图持有旧函数，但没有规定每代使用独立模块命名空间，或禁止原地 `importlib.reload`。原地 reload 会复用模块对象及其 globals，旧函数可能看到新一代写入的全局定义。另一个承诺要求 manager 确认没有图引用后 unload；`GraphSpec` 只保存 `NodeFn`，不保存 generation lease，也没有图引用追踪策略。  
   **建议修法：** 明确每次 reload 都以独立模块身份加载，旧代际不原地修改；定义 generation lease/引用计数，或删除无法可靠保证的 unload 语义，交由 Python GC 管理。  
   **验证方式：** 旧图阻塞时 reload 新版本并修改模块级变量，验证旧图仍观察旧代际；再检查 unload 仅在明确的引用策略下发生。

8. **P2 — CLI JSON 错误和 `watch` 协议仍有歧义**  
   **位置：** [ADR 21 §5.1、§7](<E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:107>)。  
   **问题与证据：** 同名歧义在 §5.1 是 `VALIDATION`，错误码表却列为 `NOT_FOUND`；API version 的非法值也同时落入一般 `VALIDATION` 和 `API_VERSION`。`--json` 是默认输出还是可选模式、argparse 用法错误是否也输出 JSON、文本模式错误写到哪里，都没有写清。`watch` 虽称有界轮询，但 interval/duration 的单位、上下限、事件 schema、运行中失败后的终止事件和退出码均未定义。  
   **建议修法：** 为每种输入错误指定唯一错误码及优先级；定义 `--json` 的作用范围和所有错误的 stdout/stderr 行为。给 `watch` 明确的数值上下限、NDJSON 事件 schema、结束/失败事件和退出码规则。现有 `loop_graph_core.cli` 的错误输出是 stdout 为空、错误写 stderr；新模块可以有自己的 JSON 错误契约，但不要笼统称为“沿用核心 CLI”。  
   **验证方式：** 为每个错误码做输入到输出的表驱动测试；验证用法错误、运行错误和 watch 中途失败均可由机器解析，并验证 duration/interval 边界。现有 CLI 契约可参照 [cli.py](<E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/cli.py:6>)。

9. **P2 — 稳定 API 和唯一扩展点的验收还不能证明集成价值**  
   **位置：** [ADR 21 §2、§3、§10](<E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:26>) 与 [ADR 20 §2](<E:/_Proj/LangGraphProj/loop-graph-core/docs/design/20-compatibility-contract.md:18>)。  
   **问题与证据：** `Plugin`、`plugin_node`、manager 和工厂协议被列为稳定面，但公共签名、默认值、装饰器注册语义和错误优先级未完全定型。示例同时用 `@plugin_node("echo")` 和 `nodes={"echo": build_echo}`，没有解释这两种登记方式是否会重复。验收列出了 CLI 冒烟和四类热插拔场景，却没有明确要求插件 factory 经普通 `NodeRegistry` / DAG `build_graph` 接入并执行；也未覆盖构图中途 reload、disable/reload 竞态、entry/hash 竞态和进程外 CLI 控制。  
   **建议修法：** 在宣告 v1 稳定前冻结所有公共签名和 decorator 语义，并规定插件接入通过新增适配层完成，不能改变现有 registry 的重复注册和建图行为。增加从插件声明、DAG 构图、编译到节点执行的端到端验收，并补上上述并发和路径场景。  
   **验证方式：** 对新增公共 API 建基线检查；用一个真实插件节点走现有 DAG 两种执行引擎；增加确定性并发测试和路径攻击用例。当前四类热插拔测试不足以证明这些边界。

## Summary

优先修复 **运行时控制面、构图代际快照、reload/disable 竞态、路径与哈希定义**。这几项决定热插拔和默认禁用是否真能成立。安全说明应将“无沙箱”与“不能绕过核心锁/路径守卫”统一为同一套可兑现的边界。

兼容性方面，方案目前是新增 API，并没有直接要求破坏 ADR 20 的旧入口；但 v1 稳定承诺应等到签名、默认行为和 registry 接入方式明确后再保留。**本轮只读审查，未运行测试**。