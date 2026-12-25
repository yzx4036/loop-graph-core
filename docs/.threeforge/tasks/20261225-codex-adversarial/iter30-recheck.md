**verdict：adjust**

## Findings

1. **P2 — [tests/test_tenant_isolation.py:149](E:/_Proj/LangGraphProj/loop-graph-core/tests/test_tenant_isolation.py:149), [store.py:442](E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/store.py:442)**  
   **问题：** `repo_lock_dir` 对 `locks` 和最终仓库锁目录的防链检查已写入，但测试没有直接覆盖这两个位置。现有符号链接测试覆盖的是 `tenants` 与租户目录；仓库锁测试只检查常规路径和命名。  
   **证据：** 实现在 `store.py:443-455` 检查 `locks`、最终目录及 resolve 结果；`test_tenant_isolation.py:149-179` 只构造租户路径上的符号链接。  
   **建议：** 分别预置 `<scoped>/locks` 和 `repo-<digest>` 为指向外部目录的符号链接，断言 `repo_lock_dir` 抛 `ThreadIdError`，且外部目标未被写入。  
   **验证：** 静态检查确认实现有这些守卫，但测试覆盖不足；本次只读审查未运行测试。

## Summary

1. `validate_tenant_id` 已限制为小写 ASCII：正则是 `^[a-z0-9][a-z0-9._-]{0,63}$`；测试明确拒绝 `Acme`，并验证合法小写 ID 可用。因此大小写不敏感文件系统上的 `Acme` / `acme` 别名入口已堵住。

2. `repo_lock_dir` 已调用 `_safe_app_dir_root`。该 helper 拒绝绝对路径、反斜杠、空段、`.`、`..`，逐段检查符号链接，并校验解析结果未逃出 home；锁目录和最终目录也有防链检查。缺口在于后两项尚无直接测试。

3. 默认 `tenant_id=None` 原样返回 `app_dir`，有测试覆盖；`thread_dir` 的默认及自定义应用目录用法、`repo_lock_dir` 的默认按仓库区分用法也有现存测试。相对 `home` 传给 `repo_lock_dir` 时现在会规范化为绝对路径；这是 ADR 所述先解析 home 的行为，磁盘目标不变。