## Verdict

**adjust** — 主要修复在代码中成立；还缺少针对负路径的独立回归验证。

## Findings

1. **P2 — 演练失败测试没有逐项验证不变量。** [test_drill_side_effects.py:71](</E:/_Proj/LangGraphProj/loop-graph-core/tests/test_drill_side_effects.py:71>) 用同一个 `load_state` 替身同时破坏所有 case，断言它们一起失败。这能验证 `all_ok` 不会无条件报成功，但没有独立验证每个 case 的失败条件，例如副作用计数、去重结果、损坏文件保留和未来版本拒绝。脚本目前的 `ok` 计算确实依赖这些观察值；缺口在回归测试粒度。

2. **P2 — benchmark 的超时与失败分支没有自动化覆盖。** [bench.py:165](</E:/_Proj/LangGraphProj/loop-graph-core/benchmarks/bench.py:165>) 已记录超时、返回码及 stdout/stderr，`macro_ok` 也会反映失败并影响退出码；但测试目录没有覆盖这些分支的用例。当前判断来自静态检查，尚无故障注入证据。

## Summary

[drill_side_effects.py:227](</E:/_Proj/LangGraphProj/loop-graph-core/scripts/drill_side_effects.py:227>) 的 `all_ok` 只接受每个 case 的 `ok is True`，失败时退出码为非零。需要保留范围说明：原子写窗口没有在 `save_state` 替换过程中注入崩溃；幂等重放使用同进程内存集合。脚本将两者标为概念模拟，因此 `all_ok=true` 表示这些模拟不变量成立，不能作为真实进程崩溃或跨进程幂等的证明。

benchmark 结果包含实际引擎、LangGraph 可用性、commit，以及宏基准的超时状态和输出摘要；baseline 标注 `minigraph`、LangGraph 未安装、commit `1abda84` 和宏基准成功，字段与基准读数相符。[benchmarks/baseline.json](</E:/_Proj/LangGraphProj/loop-graph-core/benchmarks/baseline.json>)

[ADR19 §4](</E:/_Proj/LangGraphProj/loop-graph-core/docs/design/19-persistence-side-effects-adr.md:44>) 已说明矩阵是 #54 立项时的前瞻口径，当前 reader 的实现见 §8，未发现口径冲突。full_demo 的路径引导与缺失时 skip 判断明确；CLI 叶子清单和 68 步总剧本有覆盖检查，未发现当前遗漏的命令基线。[test_full_demo.py:1965](</E:/_Proj/LangGraphProj/loop-graph-core/tests/test_full_demo.py:1965>)

本次按只读范围做了静态复审，没有运行测试。