## Verdict：no-go

### Findings

- **[P1] `sync_from_disk()` 仍有独立 CLI 改盘竞态。** 代码在处理 allowlist 条目前后重读磁盘，但最后一次检查与内存提交之间没有跨进程同步：独立 CLI 可在检查通过后移除条目，宿主随后仍把新代际提交为 `enabled`。[manager.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manager.py:1027) 的检查后接着在 1040 行起提交；宿主的 `RLock` 不会阻止独立 CLI 原子替换 allowlist。反向也有缺口：快照中缺条目的停用分支只检查本进程 `state_version`，外部 CLI 新增条目不会改变它。现有并发测试覆盖快照读取后的改盘，不覆盖最终检查到提交之间的窗口。[test_plugins_core.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_core.py:1167)

- **[P2] allowlist 哈希比较仍可能被 manifest 错误遮蔽。** `read_pinned_raw()` 已先返回哈希，但 `enable`、`reload`、`sync_from_disk` 仍调用 `read_pinned_plugin()`；后者解析 manifest 后才把对象交给调用方。[manifest.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manifest.py:623) 因而在内容漂移且 manifest 无效时，这些管理路径可能先报 `VALIDATION`/`API_VERSION`，没有先裁决 `INTEGRITY`。CLI `test`、`watch`、`status` 已走 raw bytes 优先路径。

- **[P2] manifest 单方声明权限时，静态检查仍有漏口。** `PLUGIN` 未写 `permissions` 时，静态提取把权限标为 unknown，跳过一致性比较；但 `Plugin.permissions` 的默认值是空元组。于是 manifest 声明非空权限、`PLUGIN` 省略该参数时，`inspect_path` 会通过并回显 manifest 权限，动态校验才会拒绝。[manifest.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manifest.py:973) [manifest.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manifest.py:1039) 动态阶段的无条件比较已修复原来的空值绕过。

- **[P2] `list` 在 pinned 读取或解析失败时可能回显别处候选的 metadata。** `metadata` 先从发现候选初始化；allowlist 路径读取失败或 `inspect_pinned()` 失败时没有清空它。若同名候选来自另一路径，列表会把候选 metadata 放在 allowlist 路径对应的行里。[cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:428) [cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:439)

### Summary

既有两项 P1 的修复已闭环：`test` 先核对 allowlist 哈希，再从已校验的同一份 bytes 执行；reload 先写 allowlist，写失败恢复旧内存记录。[cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:625) [test_plugins_core.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_core.py:1026) `GraphSpec` 只冻结 `nodes`，编译时复制其他映射；对应兼容回归测试已加入。[spec.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/graph/spec.py:54) [engine.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/graph/engine.py:63)

未发现 P0。当前仍有一个 P1 和三个 P2，因此不建议验收。本次只读检查源码与测试，没有运行测试。