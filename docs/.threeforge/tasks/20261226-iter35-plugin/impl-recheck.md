## Verdict: **no-go**

8 项中，1、2、7 已闭环；3 的原始竞态有修复，但同一同步流程仍存在反向竞态；4、6 部分闭环；5 的功能已补齐，但状态输出有多次读取不一致风险；8 的主要测试已补齐。当前另有 **1 个 P1、3 个 P2**。

## 逐项核对

| # | 结论 | 证据 |
|---|---|---|
| 1 | **闭环** | `test` 先读取 pinned bytes 并比对 allowlist 哈希，再把同一份 bytes 暂存后执行；测试断言漂移时探针不触发，见 [cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:622) 和 [test_plugins_cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_cli.py:950)。 |
| 2 | **闭环** | reload 写 allowlist 成功后才改活动记录，写失败会恢复记录；测试检查状态、哈希、路径、版本和旧图，见 [manager.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manager.py:634) 和 [test_plugins_core.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_core.py:888)。 |
| 3 | **原始场景闭环；整体仍有 P1** | 移除分支加入了 `state_version` 仲裁，同 manager 的并发 `enable` 测试覆盖了原问题，见 [manager.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manager.py:754) 和 [test_plugins_core.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_core.py:974)。但 allowlist 有条目时的处理仍会消费过期快照，见下方 P1。 |
| 4 | **部分闭环** | 九码集合、优先级裁决和未知码归一化已有实现与组合测试；但 manifest 解析错误会在哈希可用前被抛出，watch 还会把这些错误包装成 `INTEGRITY`，见下方 P2。 |
| 5 | **功能闭环；另有 P2 一致性风险** | status 已输出 allowlist、pinned/actual 哈希、drift 和静态 metadata，并有不执行探针的测试，见 [cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:537) 和 [test_plugins_cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_cli.py:1007)。但哈希和 metadata 来自两次独立读取。 |
| 6 | **部分闭环** | manifest 与 `Plugin.permissions` 均可声明，静态和动态信息也能回显；运行时权限为空时会跳过一致性检查，见下方 P2。 |
| 7 | **闭环** | `GraphSpec` 只复制冻结 `nodes`，其余映射保持可变；编译时复制全部映射，见 [spec.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/graph/spec.py:53) 和 [test_plugins_core.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_core.py:1249)。 |
| 8 | **基本闭环** | 已覆盖 `plugin.toml` symlink、中间组件 symlink、entry 非规范边界，以及读取后替换入口/manifest；读取前打开窗口仍按 ADR 记录的威胁边界处理，见 [test_plugins_core.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_core.py:417)。 |

## Findings

### [P1] `sync_from_disk()` 可能用旧 allowlist 快照重新启用已停用插件

`_sync_from_disk()` 在开头读取 allowlist，随后处理其中的条目。若 `disable()` 或独立 CLI 在快照读取后移除了条目，处理条目时仍会基于旧快照加载插件。此时 `start_version` 是停用提交之后才捕获的，后续版本检查不会发现旧快照；插件顶层代码会执行，内存状态也可能重新变成 enabled，而磁盘条目已不存在。关键路径见 [manager.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manager.py:751)、[manager.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manager.py:798) 和 [manager.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manager.py:821)。

现有并发测试覆盖的是“缺条目快照后，同 manager `enable` 使版本变化”，没有覆盖“有条目快照后发生 disable”。独立 CLI 改盘也不会增加宿主 manager 的 `state_version`。

### [P2] manifest 错误会遮住哈希优先级，watch 仍可能误报 `INTEGRITY`

`read_pinned_plugin()` 在返回 raw bytes 和哈希前就调用 `_parse_manifest()`；遇到非法 TOML 或错误 API 版本时，哈希无法交给调用方比较，见 [manifest.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manifest.py:609)。CLI watch 随后把 `read_pinned_plugin()` 抛出的任何 `PluginError` 都包装成 `INTEGRITY`，见 [cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:731)。

因此，allowlist 哈希匹配但 manifest 声明错误时，watch 也可能报 `INTEGRITY`；内容已漂移且 manifest 无效时，`test` 也会先收到 manifest 错误，无法按优先级裁决 `INTEGRITY`。现有 watch 测试只覆盖 `plugin.py` 语法错误，没有覆盖 manifest 错误。

### [P2] 动态计算为空的 permissions 可绕过声明一致性检查

静态分析遇到不可解析的 `permissions` 表达式会标为 unknown，见 [manifest.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manifest.py:955)。动态阶段仅在 `plugin.permissions` 非空时比较 manifest 声明，见 [manifest.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manifest.py:1125)。

例如 manifest 声明 `["net"]`，而 `Plugin(permissions=permission_fn())` 在运行时返回空列表，动态校验会放行并回显 manifest 的 `["net"]`。这不符合“两处同时声明时必须一致”的契约。

### [P2] status/watch 的哈希与 metadata 不是同一份读取

status 先从一次读取取 `actual_sha256`，再调用 `manager.inspect_path()` 重新读路径取 metadata，见 [cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:554) 和 [cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:569)。watch 也采用相同的两次读取，见 [cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:732) 和 [cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:751)。

文件在两次读取之间变化时，输出可能把旧哈希与新 metadata 拼在一起，甚至显示 `drift=false` 但 metadata 来自未固定版本。

## Summary

原两项 P1 的直接问题已修复，GraphSpec 兼容范围也已收回；当前阻止验收的是同步读取旧 allowlist 后仍可越过 disable，以及上述错误码、permissions 和状态读取一致性缺口。没有发现 P0。

本次按只读方式检查了实现和测试源码，未运行测试。