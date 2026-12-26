## Verdict：adjust

### Findings

- **[P2] 部分 allowlist 快照仍未持有跨进程锁。** `_sync_from_disk()` 的初次读取和重试读取直接调用 `_read_allowlist()`，见 [manager.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manager.py:914) 和 [manager.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manager.py:990)。`PluginManager.status()` 在无内存记录时也会锁外读盘，[manager.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manager.py:200)。若独立 CLI 正好原子替换 allowlist，读操作可能因前后文件身份不同而报 `INTEGRITY`；`PluginManager.watch()` 会因此终止。CLI 的 list/status/watch 主快照已有持锁保护，但 reload 的预检读取也仍在锁外，[cli.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/cli.py:512)。

- **[P2] 静态 permissions 检查仍可被 `**kwargs` 绕过。** `_extract_plugin_call_args()` 过滤掉 `keyword.arg is None` 的关键字展开，[manifest.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manifest.py:944)，随后把它视作 `PLUGIN` 未声明 `permissions`。例如 manifest 写 `permissions = []`，而 `Plugin(...)` 通过 `**{"permissions": ["net"]}` 传入权限时，静态检查会通过并回显空权限；动态校验才会拒绝。直接省略参数的原漏口已修复，但静态一致性尚未完全闭环。

### Summary

原 P1 已闭环：enable、disable、reload、sync 的最终 allowlist 检查与内存提交受同一跨进程锁保护；锁序未发现死锁环。对应并发回归覆盖最终检查到提交期间的外部 disable，以及反向新增条目场景，[test_plugins_core.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_core.py:1864)。

哈希优先解析已修复：enable/reload/sync 先读 raw 并比较 pinned 哈希，漂移且 manifest 非法时报 `INTEGRITY`。list 的 allowlist metadata 不再回退到其他发现候选；status/watch 也在锁内读取，并从同一份 pinned bytes 取得哈希和 metadata。

未发现 P0 或 P1。以上两项 P2 建议调整后验收。本次只读检查源码与测试，未运行测试。