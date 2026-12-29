# 插件层兼容迁移与接入指南（面向下游 AI 会话）

> 适用对象：基于 `loop-graph-core` 的下游产品作者，以及负责迁移的 AI 编码会话。
> 当前状态：**v0.10.0 已落地（#78/#77/#76 同迭代交付）**。兼容契约如下。

## 结论：这不是破坏性变更

按 ADR 20（v0.7.0+ 禁止破坏性升级）和 #78/#77/#76 的规划，插件路线**必须向后兼容**：

- 现有 Python `node_factory` 插件继续可用。
- 现有 `PluginManager` / `@plugin_node` / `Plugin` / `inspect|validate|enable|disable|reload|status|test|watch` CLI 行为保持兼容。
- 现有 allowlist/sha256/热插拔/旧图保留语义保持兼容。
- `#78` 只新增通用插件系统能力模型与数据契约。
- `#77` 只把 `node_factory` 迁移为通用插件系统的一个扩展点实现。
- `#76` 只新增声明式一等插件包（YAML/JSON/Markdown），与 Python 节点插件同级。

如果实现需要破坏上述任一项，必须停下并改为“新增并行入口 + 兼容层 + MIGRATION”，不能直接替换。

## 给下游 AI 会话的执行指令（可直接复制）

```text
你正在为一个基于 loop-graph-core 的下游产品做插件层迁移。
硬约束：
1. 遵守 ADR 20：不删除/不改名现有公共 API，不改变默认行为，不破坏现有 node_factory 插件。
2. 先等 #78 通用插件系统落地，再做 #77 迁移，再做 #76 声明式插件。
3. 现有 Python 节点插件（Plugin/@plugin_node/node_factory）必须原样可用。
4. 新能力只能以增量方式加入：新扩展点、新 loader、新字段默认不影响旧路径。
5. 每步都跑：ruff、mypy、pytest、scripts/check-compatibility.py、scripts/check-demo-sync.py。
```

## 当前可安全使用的写法（v0.9.0 现状）

```python
from loop_graph_core.plugins import Plugin, plugin_node

@plugin_node("say_hello")
def build_say_hello(node):
    def run(state):
        return {"message": "hello"}
    return run

PLUGIN = Plugin(name="hello-plugin", version="0.1.0", api_version="1")
```

```bash
python -m loop_graph_core.plugins validate ./plugin.py --json
python -m loop_graph_core.plugins enable hello-plugin --path ./plugin.py --home /tmp/lgc --json
```

这套写法在 #78/#77/#76 期间必须保持可用。

## 迁移路线（按顺序）

### 阶段 1：#78 通用插件系统
- 新增能力模型、扩展点注册、受控数据契约、安全/生命周期。
- 不要求下游立刻改代码。

### 阶段 2：#77 node_factory 迁移
- `node_factory` 变成通用插件系统中的一个扩展点实现。
- 下游现有节点插件不改；若包名/内部结构调整，必须提供兼容导入与 MIGRATION。

### 阶段 3：#76 声明式节点插件
- 新增 YAML/JSON/Markdown 一等插件包。
- Python 插件与声明式插件同级；都走 allowlist/hash/validate/enable/reload/watch/热插拔。

## 落地结果（v0.10.0）

- **#78 通用插件系统**：新增 `loop_graph_core.plugins.loader`（`PluginLoader` 协议、`LoadedPlugin`、`default_loaders()`、`detect_loader()` / `detect_plugin_format()`）；`PluginManager` 可按 loader 注册表分派格式；allowlist 增可选 `format` 字段且旧格式完全兼容。
- **#77 node_factory 迁移**：`PythonPluginLoader` 承载既有 `Plugin` / `plugin_node` / `PluginManager` 逻辑，不再作为 Manager 内的硬编码特例；公共签名、CLI/JSON/0-1 退出码/错误码/allowlist/sha256/热插拔/旧图保留语义不变。
- **#76 声明式节点插件**：新增 `loop_graph_core.plugins.declarative`，支持 `plugin.yaml` / `plugin.json` + 可选模板文件；节点 kind 白名单 `template` / `prompt` / `map` / `if`；不执行代码、不做动态 import/eval；哈希覆盖 manifest 与全部被引用模板文件；未知字段/kind/文件引用 -> `VALIDATION`，漂移 -> `INTEGRITY`。声明式插件与 Python 插件同级走全部 CLI 生命周期。

声明式插件样例与字段约束见 [plugins.md](plugins.md) §3.1。

## 下游产品接入建议

- 业务节点先继续用 Python `node_factory`（稳定）。
- 产品只依赖文档化的公共 API，不依赖 `loop_graph_core.plugins.*` 私有内部。
- 需要扩展非节点能力时，等待 #78 的扩展点契约，不要自己 monkey-patch 框架内部。
- 对用户暴露插件时，保留“受信代码”边界提示；不要宣称沙箱。

## 验收清单（迁移 PR 必过）

- [ ] 旧 Python 节点插件无需修改即可 `inspect/validate/enable/test`
- [ ] 已编译旧图不受 reload 影响（代际快拔语义不变）
- [ ] `check-compatibility.py` 通过
- [ ] `check-demo-sync.py` 通过（本仓）
- [ ] MIGRATION 记录新增能力与兼容层
