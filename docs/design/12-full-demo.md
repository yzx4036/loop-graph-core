# 12 full_demo：单 demo 总装（v0.3.2）
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 定位：一个 demo 包、一个 CLI、多种用法形态；跟随框架迭代（父票 #16）。
> 迭代 11 = 骨架合并（#17）+ provider 登录（#18，本批验收点）+ 测试基座（#19）。
> 历史说明：文中旧包名（`minimal_demo` / `review_loop`）是 0.3.2 合并时的映射左列；
> 现行命令以右列与 `python -m full_demo --help` 为准。

## 包结构

```text
examples/full_demo/
  __init__.py          # APP_DIR = ".full-demo"
  __main__.py          # from .cli import main
  cli.py               # 唯一入口：argparse + 子命令注册表
  common.py            # 公共参数（--home / --engine / --thread-id / --seed）与 JSON 输出
  commands/
    provider.py        # 迭代 11 #18
    graph.py           # 迭代 12 #20
    store.py           # 迭代 12 #21
    session.py         # 迭代 12 #22
    review.py          # 迭代 11 #17（迁移自 review_loop）
    dag.py             # 迭代 13 #23（迁移自 minimal_demo dag）
    agent.py           # 迭代 13 #24
    debug.py           # 迭代 14 #25/#26
    context.py         # 迭代 15 #27
    monitor.py         # 迭代 15 #28
    llm.py patch.py artifacts.py  # 迭代 15 #29
```

每个子命令模块提供 `register(subparsers) -> None`；新增能力 = 新模块 + 一行注册。

## 子命令地图（旧 → 新）

| 旧用法 | 新子命令 | 迭代 |
|---|---|---|
| `minimal_demo engine` | `graph engine` | 11 |
| `minimal_demo run/resume/inspect` | `session run/resume/inspect` | 11 |
| `minimal_demo dag validate/run` | `dag validate/run/inspect` | 11 |
| `review_loop run/resume/inspect` | `review run/resume/inspect` | 11 |
| （无） | `provider list/status/require` | 11（#18） |
| （无） | `demo`（总剧本） | 11（#19） |
| （无） | `graph run/parity`、`store`、`agent`、`debug dap/cdp`、`context`、`monitor`、`llm`、`patch`、`artifacts` | 12–15 |

## 约定

- 输出沿用框架 CLI 契约：stdout 单 JSON（UTF-8、中文不转义）、运行错误退出码 1。
- app_dir 统一 `.full-demo`；线程根由 `--home` 指定。
- 零外部依赖；LLM / 调试 / 采样在后续迭代用 fake。
- 旧包 `minimal_demo` / `review_loop` 删除，`pyproject.toml` 打包项切换为 `full_demo`。

## #18 provider 登录子命令

- `provider list`：聚合多个 fake backend（内置 fake OpenCode + 注册的 fake Acme），输出 Integration 列表。
- `provider status <name>`：归一化精确匹配（`opencode-go` 命中 "OpenCode Go"，`opencode` 不命中）。
- `provider require <name>`：已登录输出状态 JSON；未登录退出码 1，错误含 `opencode auth login` 指引。
- 全程不读凭据；fake backend 返回 stored / environment / 未知来源三种数据。

## 测试与验收

- `tests/test_full_demo.py`：参数化每个子命令并断言关键读数；旧测试（`test_demo_e2e` / `test_review_loop_e2e` / `test_dag_demo`）迁移后删除。
- `python -m full_demo demo`：串起全部已实现子命令。
- 每个迭代合并后 `demo` 覆盖清单同步增长；迭代 15 收口时覆盖框架全部能力。
