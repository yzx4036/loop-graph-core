# 20 兼容升级契约（自 v0.7.0 起）

> 状态：强制。适用版本：所有 `>=0.7.0` 的发布与开发线（含后续 `0.x` 与 `1.x`）。
> 关联：[design-freeze](design-freeze.md) D13 / 3-C、[MIGRATION](../MIGRATION.md)、`scripts/check-compatibility.py`。

## 1. 决策

从 `v0.7.0` 开始，我把兼容性钉死为硬规则：**后续任何改动与升级都必须向后兼容，不做破坏性升级**（说白了就是只加不删、只扩不收）。

`0.7.0` 之前的 `0.x` 阶段允许 API 调整（design-freeze 3-C）。`v0.7.0` 已经有下游业务仓接入，这条豁免到此为止。

如果真的需要不兼容的新语义，做法是新增并行 API、新模块或新命名空间，旧入口继续可用并保留原语义。想原地改签名、删字段、改落盘含义，判 No-Go，不给例外通道（这点别偷懒）。

## 2. 分层规则

| 层面 | 必须保持 | 允许 |
|---|---|---|
| 公共 API | `docs/.compatibility/baseline-v0.7.0.json` 中的模块、函数、类、方法、常量、`__all__` 导出全部保留；参数名、种类、位置顺序、默认值、返回标注不变 | 新增模块/函数/类/方法/常量；给已有函数追加带默认值的新参数或 `*args` / `**kwargs`；扩展枚举常量取值 |
| 持久化 | v0 裸对象、v1 信封的读取长期保留；已有字段语义不变；读旧文件不静默回写；覆盖前保护未知高版本与损坏文件 | 新增可选信封字段、新 kind、新版本 reader；读侧始终兼容老版本 |
| 配置与环境变量 | 已有变量名、默认值、取值语义不变；`PROVIDERS` 等枚举只增不减 | 新增可选变量与新的 provider 名 |
| 错误与异常 | 已有异常层级不变；调用方 `except LoopGraphError` 继续兜住全部框架异常 | 新增子类必须继承原基类 |
| 输入校验 | 此前合法的公开输入不得变成非法；安全加固默认不收紧既有合法入口 | 新增更严格的显式开关或新入口，默认保持兼容 |
| 版本号 | `X.Y.Z.devN` 开发线不与已发布 tag 同号（D13）；patch 只做兼容修复，minor 只做兼容新增 | 兼容范围内正常递增 patch / minor |

**不承诺降级**：本契约保证「旧版本数据 + 旧调用方」升级到新版本后继续工作；新版本写出的 persisted 格式（如 v1 信封）不保证被旧版框架读取。升级前备份 home 和线程目录。

## 3. 门禁

`scripts/check-compatibility.py` 用 AST 冻结并比较公开 API，已接入 `ci.yml` 的 `lint` 与 `release.yml` 的 `verify`：

```bash
python scripts/check-compatibility.py
```

- 基准：`docs/.compatibility/baseline-v0.7.0.json`（锚定 `v0.7.0`）与 `docs/.compatibility/baseline-v0.8.0.json`（增量冻结插件 API）；缺省检查全部 `baseline-*.json`。
- 破坏性变更（删导出、删参数、改默认值、新增必填参数等）直接让门禁失败。
- `--record` 只在 main 明确批准新兼容基线时执行；不得以刷新基线的方式掩盖破坏性改动。

## 4. 允许与禁止的对照

| 改动 | 判定 |
|---|---|
| 给 `save_state` 追加可选关键字参数 | 允许 |
| 给 `PROVIDERS` 增加新 provider 名 | 允许 |
| 新增 `schema_version` v2 reader，同时保留 v0/v1 | 允许 |
| 删除 `DisabledLLM` 或重命名 `tenant_app_dir` | 禁止 |
| 把已有参数默认值从 `None` 改成必填 | 禁止 |
| 收紧 `tenant_id` 或 `app_dir` 让此前合法值失败 | 禁止（改为新入口或显式开关） |
| 改 `load_state` 返回信封而不是业务 dict | 禁止 |

## 5. 违反处理

CI 或 Codex 对抗发现破坏性改动时，先回退到兼容设计，再按三锻重跑。我在验收时先跑 `python scripts/check-compatibility.py`，再看全量测试与对抗结论；任何一项不过都不发 tag。
