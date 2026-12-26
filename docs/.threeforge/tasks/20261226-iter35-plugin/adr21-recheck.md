## verdict：adjust

初轮 9 项中，5 个 P1 和 1 个 P2 已闭环；P1 路径与哈希、P2 CLI/watch、P2 v1 API 冻结仍有未解决之处。

## Findings

1. **P1-1：已闭环。** `inspect`、`list`、`status` 静态处理；`validate` 和 `enable` 明确会执行插件顶层代码，且属于显式操作。allowlist 的“默认禁用”边界也限定在宿主常规加载流程。见 [§5.2](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:126) 和 [§10.2](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:355)。

2. **P1-2：部分闭环。** 路径规则、哈希编码和“同一份 pinned bytes 校验并执行”都有明确定义，但有两处缺口：
   - 哈希覆盖原始 `plugin.toml`，而 `plugin.toml` 又可包含被比较的 `sha256` 字段。这样 manifest 哈希把自身也纳入摘要，无法按通常方式生成匹配值。需要定义排除该字段的规范化算法，或移除 manifest 哈希字段。
   - 路径经 `lstat`/`realpath` 检查后再按路径读取，检查与打开之间仍可发生符号链接替换。pinned bytes 关闭了“读完后替换、执行另一份内容”的窗口，但没有关闭“检查后、读取前逃出插件根”的窗口。若此类并发修改属于威胁模型，应定义安全打开与验证方式；否则要收窄路径安全承诺。见 [§4.2](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:96) 和 [§5.3](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:142)。

3. **P1-3：已闭环。** 文档明确 `safe_path` 只约束核心存储入口；插件不绕过锁和路径守卫是作者约定，框架无沙箱也不限制插件访问文件、网络或环境。见 [§3.3](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:49) 和 [§5.4](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:151)。

4. **P1-4：已闭环。** CLI 只改磁盘 allowlist，实际代际切换由宿主进程内 `PluginManager` 完成；宿主通过 `sync_from_disk()` 或 manager 的 `watch()` 应用变化。文档也明确独立 CLI 不会切换另一宿主的内存指针。见 [§7.1](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:237)。

5. **P1-5：已闭环。** 构图先取得单一不可变 registry 快照，编译图固定 callable 集合；并发构图测试也覆盖 reload/disable 竞态。见 [§6.3](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:200) 和 [§10.5](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:377)。

6. **P1-6：已闭环。** `state_version` 仲裁和 reload/disable 屏障测试都明确要求旧 reload 返回 `SUPERSEDED`，不得复活已停用插件。见 [§6.4](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:207) 和 [§10.5](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:381)。

7. **P2-7：已闭环。** 每代使用唯一模块名与独立 globals，禁止原地 `importlib.reload`；文档移除了强制 unload 与引用追踪承诺，旧代际交由 Python GC 回收。见 [§6.2](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:183)。

8. **P2-8：部分闭环。** `--json`、退出码和大部分错误码规则已具体化，但仍有相互矛盾的契约：
   - CLI `watch` 被标成“不执行插件代码”，协议却包含“插件校验/加载失败”事件；宿主的 `manager.watch()` 又会调用 `sync_from_disk()`，可能执行插件代码。需区分宿主同步 watch 与 CLI 磁盘观察 watch，并明确各自事件含义。见 [§7.1–7.4](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:237)。
   - `watch` 规定每个事件都有 `ts`、`seq`，但 `done` 示例没有这两个字段。见 [§7.4](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:295)。
   - 错误优先级规定 `API_VERSION` 高于 `RELOAD_FAILED`，但验收要求坏 `api_version` 导致的 reload 回滚返回 `RELOAD_FAILED`。需明确返回操作级错误还是根因错误。见 [§7.3](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:280) 与 [§10.4](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:370)。

9. **P2-9：部分闭环。** 插件经 registry、`build_graph`、`compile_graph` 到双引擎执行的验收链路已补上；但 API 冻结面只列出了 `PluginStatus`、`SyncResult`、`WatchEvent` 等返回类型名称，没有冻结字段或结构，尚不足以支撑这些公共返回类型的兼容基线。见 [§10.3](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:362) 与 [§11](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:389)。

## Summary

修订已解决执行时点、无沙箱措辞、CLI 与宿主控制面分工、构图快照、并发仲裁和模块隔离等主要问题。当前不建议按“已接受”状态进入实现：先修正 manifest 哈希自引用，并统一 watch、reload 错误码和公共返回类型形状。