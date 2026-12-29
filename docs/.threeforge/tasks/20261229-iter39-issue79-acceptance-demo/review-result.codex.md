## 复审结论

**Verdict：adjust。** 主路径实现扎实：S1–S6 都调用真实 loader、manager 和构图接口；模板漂移会触发 `INTEGRITY`，refresh 后旧 manager 的新图仍用旧代际，reload 后切到新值，已编译旧图继续保留旧值。自定义 loader 按 pinned 字节计算哈希、校验 `expected_sha` 和 `expected_name`，并通过真实工厂执行；没有看到伪造输出或吞掉异常的路径。

注册表字面量、无条件注册、旧 demo 实现和旧断言均保持；D16 只新增 `plugins-general`，覆盖映射和文档一致。S3 的 `skipped` 读数虽被端到端测试锁住，demo 自身还缺少对应的 `_expect`。另外，端到端测试没有锁住顶层 JSON 键集合和 `home` 的精确值。

元测试例外**正当，但确实放松了一个约束**：`generic-demo` 不再必须出现在总剧本 `steps()`；它仍有独立 E2E 测试，测试覆盖映射仍包含该叶子，D16 selector 也指向该测试。按本任务“独立验收 demo”的范围，不需要把它加入总剧本。

我没有在只读复审中重跑门禁；结论结合了 diff、任务真源，以及你提供的 main 实跑读数。

```json
{
  "verdict": "adjust",
  "resolved": [
    "S1–S6 都有真实行为调用：格式检测、同一 manager 中 Python 与声明式插件的构图执行、旧 allowlist sync、format mismatch、安全门禁、自定义 loader 共存与歧义检测。",
    "声明式与自定义 loader 的热插拔流程都实测 pinned 漂移、刷新前旧值、reload 后新值和旧编译图保留。",
    "_capture_error 只捕获 PluginError；意外异常会向外冒泡。custom loader 的哈希来自 read_pinned 字节，load 会校验 expected_sha 与 expected_name，符合任务书协议闭环。",
    "旧 plugin demo 实现和既有断言未改；register() 保留字面量 generic-demo，无条件分支；src/ 无改动。",
    "generic-demo 加入 intentionally_not_in_demo 会放松总剧本 steps() 成员约束，但独立 E2E 测试实际执行该命令，覆盖映射和 D16 selector 仍有效。该例外符合独立验收 demo 的范围。"
  ],
  "remaining_must_fix": [
    {
      "id": "R1",
      "severity": "P2",
      "file:line": "tests/test_full_demo.py:1164",
      "issue": "测试没有断言顶层 JSON 键集合，也没有断言 home 等于本次传入的路径。当前只检查 status 和 home 路径存在；添加契约外顶层字段仍会通过测试。",
      "expected": "断言 payload 的顶层键精确等于 architecture.md §4 列出的集合，并断言 payload[\"home\"] == str(tmp_path / \"home\")。",
      "verify": "临时在 demo 输出中加一个顶层字段并运行 test_plugin_generic_demo_end_to_end；现有断言仍会通过。加入精确键集合和 home 值断言后，该变更应失败。",
      "falsify": "若该测试已有精确顶层键集合与预期 home 值比较，则此问题不成立。"
    },
    {
      "id": "R2",
      "severity": "P2",
      "file:line": "examples/full_demo/commands/plugin.py:687",
      "issue": "legacy sync 读出了 legacy_skipped，但 demo 自身没有断言它为空。若该读数异常，命令仍可能输出 status=ok；端到端测试会失败，但单独运行验收 demo 不会 fail closed。",
      "expected": "在输出前增加 `_expect(legacy_skipped == [], ...)`，使 demo 自身验证完整 allowlist 读数契约。",
      "verify": "故障注入令 legacy sync 返回非空 skipped，同时保留 applied 与 failures 的现有读数；当前 demo 路径仍会继续输出成功摘要。增加断言后应以失败退出且不输出 status=ok。",
      "falsify": "若 skipped 非空已由 demo 自身断言拦截，或框架契约明确保证该场景不可能出现非空 skipped，则此问题不成立。"
    }
  ],
  "new_findings": [],
  "optional": [
    "两个新增自动化测试都显式传入 --home；无 --home 分支的 TemporaryDirectory/finally 清理逻辑正确，任务记录也报告手动读数，但目前没有自动回归断言检查生成的临时 home 在命令结束后已删除。"
  ]
}
```