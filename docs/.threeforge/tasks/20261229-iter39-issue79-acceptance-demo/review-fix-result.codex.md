## 复审结论：**go**

R1、R2 均已闭环；在指定的五个文件 diff 中没有发现新的 P1/P2。

- **R1 已修复。** [test_plugin_generic_demo_end_to_end](</E:/_Proj/LangGraphProj/loop-graph-core/tests/test_full_demo.py:1160>) 精确断言 9 个顶层键，并断言 `payload["home"] == str(tmp_path / "home")`。增删顶层字段会使集合断言失败，home 值改变会使精确比较失败。
- **R2 已修复。** [S3 断言](</E:/_Proj/LangGraphProj/loop-graph-core/examples/full_demo/commands/plugin.py:690>) 要求 `legacy_skipped == []`，失败消息包含 `legacy_skipped!r` 的实际读数。断言抛出的 `RuntimeError` 会由 CLI 转为退出码 1；执行路径没有吞掉该异常，也不会继续输出 `status=ok`。
- **临时 home 回归已补齐。** [新测试](</E:/_Proj/LangGraphProj/loop-graph-core/tests/test_full_demo.py:1285>) 通过 `run_cli("plugin", "generic-demo")` 启动子进程，没有传 `--home`，并断言输出的临时 home 在命令结束后已删除。demo 的 manager 都使用临时 home 下的场景目录；路径检查用 `Path` 处理平台原生路径，未见 Windows 路径问题。
- **回归抽查通过。** 旧 `plugin demo` 实现和原测试断言未改；`register()` 仍以字面量注册 `generic-demo`，没有条件分支；`src/` 零改动；`DEMO_COVERAGE.json` 仅新增 `plugins-general` area，既有 area 未动。总剧本的 `intentionally_not_in_demo` 例外仍有独立 E2E 测试和对应 D16 selector 支撑，理由成立。

本次未重跑全量门禁；上面的门禁读数按你提供的结果记录。另，工作区状态显示 `.gitignore` 有修改且 `docs/.threeforge/` 有未跟踪材料；它们不属于指定的五文件 diff，因此没有纳入这次实现结论。

```json
{
  "verdict": "go",
  "resolved": [
    "R1：端到端测试精确锁定 architecture.md §4 的 9 个顶层键，并精确断言 home 值。",
    "R2：demo 对非空 legacy_skipped 直接抛 RuntimeError，错误消息包含实际读数；CLI 返回非零退出码，不输出 status=ok。",
    "Optional：新增无 --home 子进程回归，验证临时 home 在命令完成后已清理。",
    "旧 plugin demo、register() 字面量无条件注册、src/ 零改动、既有 DEMO_COVERAGE area 均通过抽查；元测试例外仍正当。"
  ],
  "remaining_must_fix": [],
  "new_findings": [],
  "optional": [
    "当前工作区另有 .gitignore 修改与 docs/.threeforge/ 未跟踪材料；它们不在本次指定的五文件复审范围内。"
  ]
}
```