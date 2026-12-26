# 下游产品最小模板（可复制）

这是一个最小可运行模板：基于 `loop-graph-core` 做自己的产品。

## 1. 复制后改名

- 把 `my_product` 改成你的包名
- 把 `pyproject.toml` 里的 `name` / `description` 改掉

## 2. 安装并运行

```bash
python -m venv .venv
.venv\Scripts\Activate.ps1   # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
python -m my_product run --topic "hello"
```

## 3. 目录

```text
src/my_product/
  graph.py   # 图与节点
  cli.py     # 命令行入口
tests/
  test_smoke.py
```

下一步：按第 3 册把 state、gate、session、插件接进来。


## 说明

- 本模板默认不依赖系统 `patch`。
- 如果你后续接入 `loop_graph_core.toolkit` 的补丁能力，请确保系统已安装 `patch`（Windows 推荐 Git for Windows）。
