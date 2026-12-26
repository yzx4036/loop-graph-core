## Verdict：NO-GO

### Findings

1. **P1 — `__main__.py` 分派检查仍可被绕过。**  
   [`_check_main_dispatch`](E:/_Proj/LangGraphProj/loop-graph-core/scripts/check-demo-sync.py:258) 只要在 AST 任意位置找到从 `.cli` 导入 `main`，以及任意位置对名为 `main` 的函数调用，就判定通过；它没有验证入口执行路径真的调用了 `cli.main()`。例如把 `main()` 放进未调用的函数，实际入口不调用，检查仍会通过。当前两个 `__main__.py` 本身分派正确，但门禁尚不能可靠拦住回归。命令注册中的显式 `if` 分支会标记为歧义并失败关闭。

2. **P2 — full_demo 的未知开关校验没有按命令路径区分。**  
   [`_option_specs`](E:/_Proj/LangGraphProj/loop-graph-core/scripts/check-demo-sync.py:348) 将所有 full_demo 命令模块的开关汇总成一张表。因此，某个命令上合法的开关可能被另一条命令误认成合法；例如 `graph run` 上的 `--root` 会被 `context` 命令中的声明放行，尽管该开关不属于 `graph run` 的 parser。对完全未声明的开关及必需值缺失，当前检查和负例覆盖有效；脚本选项缺值也有测试覆盖。

3. **P2 — selector 检查只看模块级 `test_*` 名称，仍不保证 pytest 可收集。**  
   [`_test_function_names`](E:/_Proj/LangGraphProj/loop-graph-core/scripts/check-demo-sync.py:473) 会接受模块级 `test_*` 函数，但没有排除 `@pytest.fixture` 等会阻止该函数作为测试项收集的装饰器。现有负例只覆盖类内方法，未覆盖此类模块级不可收集函数。

### 范围与验证

- **范围审查：无发现。** D16 文档限定在本框架仓；CI/release 只在本仓执行门禁，工作树中未见下游仓改动。
- **P0：无。** 但以上 P1/P2 未闭环，因此整体仍为 NO-GO。
- 只读运行 `python -B scripts/check-demo-sync.py`：通过，报告 **42 个公开模块、16 个 area**；这不能消除上述静态检查盲点。