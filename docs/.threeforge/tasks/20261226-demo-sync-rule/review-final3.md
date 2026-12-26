## Verdict：NO-GO

**P0：无。仍有 1 个 P1、1 个 P2。**

1. **P1 — 入口检查仍接受非入口调用。**  
   [检查器](E:/_Proj/LangGraphProj/loop-graph-core/scripts/check-demo-sync.py:284) 不再把未调用函数体里的 `main()` 算作分派，但仍扫描任意顶层语句。只读探针确认，`from .cli import main` 后写 `if False: main()` 会通过；把导入的 `main` 重绑定后在入口块调用，也会通过。因此尚未限定为入口块对 CLI `main` 的有效调用。

2. **P2 — full_demo 选项校验仍会误收、误拒。**  
   [选项收集](E:/_Proj/LangGraphProj/loop-graph-core/scripts/check-demo-sync.py:377) 汇总整个命令模块的选项，故 `graph engine --fail` 会通过，尽管 `--fail` 只属于 `graph run`。另外，[命令模块识别](E:/_Proj/LangGraphProj/loop-graph-core/scripts/check-demo-sync.py:473) 没跳过前置全局选项的值；`python -m full_demo --home /tmp/demo graph run --fail` 会被误拒。不同模块间的开关（例如 `graph run --root`）和缺值（例如 `context search --root`）则能被拒绝。

## 已确认项

- **`test_selector`：无发现。** [检查器](E:/_Proj/LangGraphProj/loop-graph-core/scripts/check-demo-sync.py:516) 排除 `@pytest.fixture`，且 [测试](E:/_Proj/LangGraphProj/loop-graph-core/tests/test_demo_sync.py:273) 覆盖了该反例。
- **范围：通过。** 当前 `git status` 列出的变更都在 `loop-graph-core` 仓内。
- `python -B scripts/check-demo-sync.py` 通过：42 个公开模块、16 个 area。
- **回归：未确认。** 本次只读审查没有运行 pytest；静态门禁通过不等于运行回归通过。