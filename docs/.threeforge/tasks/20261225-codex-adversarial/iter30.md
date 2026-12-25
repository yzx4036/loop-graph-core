## verdict

**no-go**

## findings

1. **P1** — [store.py:185–196](<E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/store.py:185>)

   **问题：**大小写不同的合法 `tenant_id` 在大小写不敏感文件系统上会落到同一目录，破坏租户隔离。

   **证据：**校验接受并原样返回大小写混合的 ID；测试也把 `Acme` 列为合法值（[test_tenant_isolation.py:61–65](<E:/_Proj/LangGraphProj/loop-graph-core/tests/test_tenant_isolation.py:61>)）。在 Windows 和常见的大小写不敏感 macOS 文件系统上，`Acme` 与 `acme` 是同一路径，线程 state 和锁都会别名共享。ADR 声称租户路径互不相等（[18-multi-tenant-adr.md:59–63](<E:/_Proj/LangGraphProj/loop-graph-core/docs/design/18-multi-tenant-adr.md:59>)），但未覆盖此情况。

   **建议修法：**要求租户 ID 使用规范化的小写 ASCII 并拒绝大写；若要保留大小写区分，使用能在大小写不敏感文件系统上区分 ID 的目录编码。

   **验证方式：**增加 `Acme`/`acme` 用例，在 Windows 和大小写不敏感文件系统上验证它们不能映射到同一租户目录、锁或 state。

2. **P2** — [store.py:249–257](<E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/store.py:249>)

   **问题：**租户仓库锁路径没有像线程目录一样检查 `app_dir` 的路径逃逸和符号链接。租户路径由 `tenant_app_dir` 拼接生成（[store.py:199–210](<E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/store.py:199>)），而 `repo_lock_dir` 直接返回拼接路径；随后 `thread_lock` 会递归创建锁目录（[store.py:425–427](<E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/store.py:425>)）。因此，若 `tenants` 或租户目录是指向别处的链接，不同租户的仓库锁可能共享或落到 `home` 之外。当前线程目录有逐段链接检查（[store.py:260–287](<E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/store.py:260>)），仓库锁没有对应保护。

   **证据：**锁隔离测试只使用普通目录（[test_tenant_isolation.py:168–180](<E:/_Proj/LangGraphProj/loop-graph-core/tests/test_tenant_isolation.py:168>)）；ADR 声称租户不共享锁，但其链接边界说明只覆盖 `thread_dir`（[18-multi-tenant-adr.md:52–63](<E:/_Proj/LangGraphProj/loop-graph-core/docs/design/18-multi-tenant-adr.md:52>)）。这会影响锁隔离；未发现此路径直接读取对方 state 的机制。

   **建议修法：**为仓库锁路径增加基于 resolved `home` 的 containment 和逐组件符号链接检查，并拒绝不安全的绝对或 `..` 型 `app_dir`；或收窄文档中的锁隔离保证。

   **验证方式：**增加 `tenants`/租户目录预置符号链接的用例，确认锁路径被拒绝且不会在链接目标创建锁；补充绝对路径和 `..` 型 `app_dir` 的越界检查。

## summary

`tenant_id` 本身的分隔符、保留名和结尾点校验有效，`tenant_id=None` 保持旧布局且信任模型文档清楚；但大小写别名会破坏核心隔离承诺，仓库锁路径也缺少链接防护，建议修复后再通过。