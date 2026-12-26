## Verdict：no-go

D16 作为硬门禁目前有可复现的覆盖漏洞。`plugin demo` 的输出断言和旧图保留断言是实的，总剧本 CLI 叶子覆盖也已登记；但门禁仍可能在新增公开模块或命令目标未真正覆盖时通过。

## Findings

1. **High — 新模块可继承目录映射而绕过同步**  
   [check-demo-sync.py](E:/_Proj/LangGraphProj/loop-graph-core/scripts/check-demo-sync.py:44) 会枚举公开模块，但随后允许目录前缀覆盖所有后代；例如清单里的 `graph/` 和 `plugins/` 会自动覆盖该目录下未来新增的 `.py`，无需新增 demo 或测试映射。[同一脚本](E:/_Proj/LangGraphProj/loop-graph-core/scripts/check-demo-sync.py:47) 还会排除名为 `__init__.py` 的文件，公共包入口因此不参与检查。  
   **建议：**要求新增公开模块有精确映射，或让新增文件不能被既有目录前缀自动吸收；把公共 `__init__.py` 纳入盘点。  
   **验证：**现有反例只新增未覆盖目录中的模块，没有覆盖“在已映射目录里新增模块”的情况。

2. **High — demo 命令目标检查不验证完整命令路径**  
   [full_demo 检查](E:/_Proj/LangGraphProj/loop-graph-core/scripts/check-demo-sync.py:92) 将所有命令模块源码拼起来，再独立查找每个 token。它不核对完整的 argparse 路径，也不确认模块确实在 `COMMANDS` 注册。`python -m loop_graph_core.plugins ...` 只检查 `__main__.py` 是否存在；`python scripts/...` 也只检查脚本文件存在。[目标分派](E:/_Proj/LangGraphProj/loop-graph-core/scripts/check-demo-sync.py:108) 因此可让未注册叶子或无效插件 CLI 子命令通过。  
   **建议：**按完整嵌套路径检查实际注册树；插件 CLI 和脚本目标也检查具体子命令，而非只检查入口文件。  
   **验证：**测试目前覆盖缺失叶子和缺失入口，不覆盖“token 都存在但路径不存在”的情况。

3. **Medium — 测试映射只证明文件存在，不证明覆盖成立**  
   [清单检查](E:/_Proj/LangGraphProj/loop-graph-core/scripts/check-demo-sync.py:153) 只对 `test` 路径调用 `is_file()`；不会核对测试名、收集测试，或确认测试与映射模块有关。新增模块也可以映射到一个已存在但不覆盖它的测试文件。修改已有模块时，既有映射保持有效，门禁不会要求更新 demo 或测试。  
   **建议：**清单登记可验证的测试选择器，并检查测试函数存在；若 D16 要求检测已有能力的修改，还需要让门禁关注变更文件，并要求相应覆盖记录或验收证据。  
   **验证：**当前 `test_demo_sync.py` 检验模块漏映射与路径缺失，但没有检验已有测试文件内容或变更映射。

4. **Medium — 演示无法证明切换由 `reload()` 完成**  
   [plugin demo](E:/_Proj/LangGraphProj/loop-graph-core/examples/full_demo/commands/plugin.py:112) 在同一个 manager 上调用 `enable(refresh=True)`，随后才调用 `reload()`。但 `PluginManager.enable()` 会直接更新活动代际（[manager.py](E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manager.py:565)），所以新图在 `reload()` 前已经可以得到 v2；后续 v2 输出不能证明热切换是 `reload()` 导致的。旧已编译图仍输出 v1 的断言可靠，漂移时的 `INTEGRITY` 断言也明确。  
   **建议：**用另一个 manager 只刷新磁盘 pinned 哈希，保留演示 manager 的 v1 活动代际；断言 refresh 后 reload 前仍是 v1，再断言 reload 后新图变为 v2。

## Summary

范围与接线整体一致：CI `lint` 和 release `verify` 都在本仓调用门禁，ADR 20 兼容性检查仍保留，未见对基线的改动。默认调用从脚本所在仓库读取；`--root` 可手动指定其他目录，但当前 workflows 没有这样做，因此未见自动影响下游仓的路径。

我运行了 `python scripts/check-demo-sync.py`，当前清单通过：37 个公开模块、16 个 area。**没有运行 pytest**；现有 CLI 叶子测试清单中已加入 `plugin demo`，静态检查未发现它破坏总剧本叶子覆盖结构。