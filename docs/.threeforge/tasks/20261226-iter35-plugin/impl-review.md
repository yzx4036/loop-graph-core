## Verdict: adjust

实现把静态读取与动态执行分开了：`inspect`、发现/list、status 和 CLI `watch` 的路径都是 AST/manifest 读取；`validate`、`enable`、宿主 reload/sync 从读取到的 pinned bytes 执行。路径拒绝、allowlist 哈希校验、独立代际和旧图保留也有对应实现与测试。

不过，`test` 会先执行漂移后的插件再报 `INTEGRITY`；reload 有写盘失败后仍切换内存代际的非原子路径。另外还有同步竞态和契约输出缺口，当前不建议按 ADR 验收。

## Findings

### [P1] `test` 在比对 allowlist 哈希前已经执行插件

**位置：** [cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:530)

**问题与证据：** 不带 `--path` 时，代码取出 allowlist 的 pinned `path` 和 `sha256`，但先调用临时 manager 的 `enable()`；它会读取并执行当前磁盘 bytes。哈希只在 `enable()` 返回后才比较（530–543）。因此插件漂移后，`test` 会运行未被 allowlist 授权的内容，再返回 `INTEGRITY`。现有测试确实覆盖漂移时 `test` 返回 `INTEGRITY`，但没有探针断言执行前被拦住，形成假阳性（[test_plugins_cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_cli.py:205)）。

**建议修法：** 先从路径读出一次 pinned raw bytes，比较其哈希与 allowlist 哈希；匹配后从同一份 bytes 执行并继续测试。不要在比较之后重新读路径。

**验证方式：** enable 插件并固定哈希，修改插件顶层代码加入文件探针；运行无 `--path` 的 `test`。应返回 `INTEGRITY`，探针文件不得出现。未漂移时仍断言测试执行的是 pinned 版本。

### [P1] reload 写 allowlist 失败时，内存代际已经切换

**位置：** [manager.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manager.py:568)

**问题与证据：** reload 先把记录改成 `enabled` 并替换 `active_generation`（568–579），之后才读取和写 allowlist（580–589）。若 `_write_allowlist()` 抛错，操作向调用方失败，但记录已指向新代际，且 `state_version` 尚未递增；没有回滚旧记录。即使哈希没变，模块 globals 和顶层副作用也可能已经换代，违反失败回滚和原子提交约束。

**建议修法：** 在改变记录前完成必要的 allowlist 写入；写入失败时保留旧记录和旧代际。若路径未变化，不要为 reload 做无必要的 allowlist 重写。

**验证方式：** monkeypatch allowlist 写入使其抛出异常，再调用 reload；断言异常返回后 `state`、`active_sha256`、路径和 `state_version` 都保持旧值，旧图与新构图都仍使用旧代际。

### [P2] `sync_from_disk()` 的移除处理可能覆盖较新的 `enable`

**位置：** [manager.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manager.py:656)

**问题与证据：** `_sync_from_disk()` 先读取一次 allowlist 快照，之后对快照里不存在的记录直接提交 `disabled`（656–681）；此分支没有捕获并核对操作起始时的 `state_version`。若它读取到条目缺失后暂停，另一个线程通过同一 manager 成功 `enable()` 并写回条目，旧同步仍可能随后把新记录停用。最终磁盘有 allowlist 条目，内存却是 `disabled`。

**建议修法：** 移除条目时也做版本仲裁：捕获快照对应的版本，在锁内提交前核对；版本已变化则放弃旧移除结果并重新读取磁盘。

**验证方式：** 用 barrier 暂停 sync 在读取“条目缺失”之后，期间调用 `enable()`，再放行 sync；断言最终状态与 allowlist 一致，且新构图可用该插件。

### [P2] 错误码优先级没有被实际执行

**位置：** [cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:77)、[manifest.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manifest.py:606)

**问题与证据：** `ERROR_CODE_PRIORITY` 只定义了顺序，没有被用来裁决错误。manifest 同时含 `sha256` 和不支持的 `api_version` 时，解析器先在 606–607 抛 `VALIDATION`，但 ADR 的优先级把 `API_VERSION` 排在 `VALIDATION` 前。另一个例子是 CLI watch：allowlist 哈希匹配后，若静态解析失败，代码仍把该错误包装成 `INTEGRITY`（[cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:645)）。此外 `PluginError` 接受任意 code，CLI 直接输出该值，九个稳定错误码并未封闭。

**建议修法：** 在解析与 CLI 错误映射处执行统一的根因裁决；静态声明错误保留 `VALIDATION`，只把哈希不匹配或路径漂移映射为 `INTEGRITY`。同时限制或规范化 `PluginError.code`，把次要适用错误放入 `details.additional`。

**验证方式：** 增加组合错误表：manifest 同时含禁用的 `sha256` 和错误 API 版本；allowlist 哈希匹配但插件语法无效；插件顶层抛出未知 code。断言主码符合优先级且输出始终属于九码集合。现有 CLI 表覆盖七码，未覆盖完整错误码和组合优先级（[test_plugins_cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_cli.py:159)）。

### [P2] CLI `status` 没有返回 ADR 要求的静态 metadata

**位置：** [cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:495)

**问题与证据：** ADR §7.2 定义 `status` 应返回 allowlist、pinned 哈希和静态 metadata。当前 `_cmd_status()` 只序列化 `PluginStatus`，不读取插件静态信息，也没有实际哈希或 drift 信息（495–503）。`list` 会做静态解析，`status` 则没有同等信息。

**建议修法：** 在 status payload 中补充静态 `PluginInfo` 与磁盘哈希/drift 字段；保持静态路径，不执行插件代码。

**验证方式：** 给插件顶层加入探针；status 应包含 `dynamic_validated=false` 的静态 metadata 和正确 drift 状态，探针不触发。

### [P2] permissions 元数据目前无法声明或回显

**位置：** [manifest.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manifest.py:58)

**问题与证据：** ADR 要求 `inspect` 回显插件自声明的 permissions。当前允许的 manifest 字段集合没有 `permissions`，`Plugin` 也没有对应声明字段；静态和动态 `PluginInfo` 都硬编码 `permissions=()`（静态处见 934–942）。因此合法插件没有途径声明权限元数据，CLI 返回空列表不是解析结果。

**建议修法：** 明确 permissions 的声明位置与类型，在 manifest/插件声明 API 中加可选字段，并让静态解析与动态校验一致回显。若 v1 不支持，应修订 ADR 的 inspect/permissions 契约。

**验证方式：** 增加声明 permissions 的插件样例，确认 inspect 回显原值、dynamic validation 一致，且没有执行插件顶层代码。

### [P2] `GraphSpec` 冻结范围超出 ADR 20 写明的兼容改动

**位置：** [spec.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/graph/spec.py:53)

**问题与证据：** 当前 `__post_init__` 把 `nodes`、`edges`、`conditional_edges`、`parallel_edges` 全部复制并转成只读映射（55–58）。ADR 20/21 明确要求冻结 `nodes`；原工作树中其余映射仍可通过传入 dict 或 `spec.edges[...]` 修改。现在这些此前可用的操作会失效，可能构成兼容性收紧。

**建议修法：** 按兼容契约只在 `GraphSpec` 上冻结 `nodes`；`compile_graph()` 已复制所有映射，可继续保证编译后冻结。若要冻结全部字段，先在兼容契约中明确这是允许的变更。

**验证方式：** 增加回归用例覆盖构造后修改传入的 edges/conditional/parallel dict，以及直接修改 `spec.edges`；确认未编译图保持旧行为，编译图仍固定编译时副本。

### [P2] 路径安全测试没有覆盖若干真实边界

**位置：** [test_plugins_core.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_core.py:255)、[test_plugins_core.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_core.py:462)

**问题与证据：** 现有路径测试覆盖 `..`、绝对 entry、盘符/UNC、根和入口 symlink；读取漂移测试通过改写不同大小的入口触发元数据变化。尚未覆盖 `plugin.toml` symlink、插件根路径中间组件 symlink、entry 的 `.`/空段/单独反斜杠，以及替换入口或 manifest 的读取竞态。实现虽有相关检查，但这些边界目前没有测试证据。

**建议修法：** 增加参数化路径用例和可控读屏障测试，分别验证 `PATH_ESCAPE`、`INTEGRITY` 与“不执行、不写 allowlist”。

**验证方式：** 在支持 symlink 的平台运行全部攻击用例；不支持时明确 skip 原因。竞态测试应断言执行探针未触发且 allowlist 未变化。

## Summary

主要静态/动态时点和 pinned-bytes 机制基本落实；`NodeRegistry.snapshot()`、`compile_graph()` 的 callable 复制、异常继承也有实现与对应测试。当前最关键的修复是让 `test` 在执行前核对权威哈希，并让 reload 的磁盘写入与内存切换成为原子提交。之后应补上 sync 版本仲裁和错误码优先级测试。

本次只读审查，没有运行测试。