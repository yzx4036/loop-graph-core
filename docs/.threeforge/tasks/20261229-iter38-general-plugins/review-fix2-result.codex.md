# 第三轮复审结论：**no-go**

F-01、F-03、F-05、N-01 已闭环，O-02 已补上超限和边界测试。发现一项新的 P2 边界问题：恰好 4096 条、以常见换行符结尾的 YAML 会被误判为超限。

## 已闭环

- **F-01**：非标准直接文件现在先检查父目录入口标记；混有 `plugin.py` 和 `plugin.yaml` 时，目录、`custom.marker` 直接路径和 allowlist sync 均失败关闭。custom-only 目录仍能 inspect、enable、sync、reload；硬错误不会被 `_read_pinned_for_entry` 吞掉。
- **F-03**：manifest 和模板均经过同一安全读取 helper；身份检查对 `st_ino == 0` 失败关闭，并检查打开句柄身份及 reparse point。测试覆盖 manifest、模板的替换竞态和缺失 inode。
- **F-05**：`rolled_back` 跳过条件现在比较 format；只修正 format 后，sync 会重试成功。
- **N-01**：公开 `detect_plugin_format` 和 `PythonPluginLoader.can_load` 恢复无标记目录的旧语义。`detect_loader` 在默认 loader 加 custom loader 时仍能选中 custom；默认 loader 下无 custom 认领时仍回到旧 `NOT_FOUND` 行为。
- **O-02**：新增 YAML 行数超限及边界测试。

## 整体兼容检查

当前 diff 未见公开签名变更或 CLI、稳定错误码、旧 allowlist 缺失 `format` 的读取、热插拔及旧图代际语义破坏。新增 format 字段是可选的，旧 allowlist 仍按路径检测。

本轮按 diff 和测试静态复审；你提供的门禁结果未重新执行。

## 剩余问题

- **N-02（P2）**：[declarative.py:109](<E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/declarative.py:109>) 用 `normalized.split("\n")` 计数。文本有末尾换行时会多出一个空元素，因此恰好 4096 条物理行、末尾带换行的 manifest 被算作 4097 行并拒绝。现有边界测试在 [test_plugins_declarative.py:1750](<E:/_Proj/LangGraphProj/loop-graph-core/tests/test_plugins_declarative.py:1750>) 构造的是没有末尾换行的输入，漏掉了常见文件形式。

- **N-03（P3，可选）**：[loader.py:499](<E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/loader.py:499>) 在只注册 custom loader、且没有 loader 认领无标记目录时，会抛原探测错误 `VALIDATION`；文档 [plugins.md:136](<E:/_Proj/LangGraphProj/loop-graph-core/docs/plugins.md:136>) 对无 loader 认领的目录承诺 `NOT_FOUND`。可让实现返回 `NOT_FOUND`，或把文档限定为默认注册表场景。

```json
{
  "verdict": "no-go",
  "resolved": [
    "F-01",
    "F-02",
    "F-03",
    "F-04",
    "F-05",
    "N-01",
    "O-01",
    "O-02"
  ],
  "remaining_must_fix": [
    {
      "id": "N-02",
      "severity": "P2",
      "file:line": "src/loop_graph_core/plugins/declarative.py:109; tests/test_plugins_declarative.py:1750-1755",
      "issue": "YAML 行数使用 split(\"\\n\") 计数，末尾换行会多算一个空元素；恰好 4096 条物理行且带末尾换行的 manifest 被错误拒绝。",
      "expected": "按物理行数执行 4096 行上限；允许 4096 条实际 YAML 行以换行符结尾，拒绝 4097 条实际行。",
      "verify": "增加带末尾换行的 4096 行 YAML 用例并确认通过；增加带末尾换行的 4097 行用例并确认返回 VALIDATION。",
      "falsify": "测试证明带末尾换行的 4096 条物理行输入通过，且 4097 条物理行输入返回 VALIDATION。"
    }
  ],
  "new_findings": [
    {
      "id": "N-02",
      "severity": "P2",
      "file:line": "src/loop_graph_core/plugins/declarative.py:109; tests/test_plugins_declarative.py:1750-1755",
      "issue": "YAML 行数使用 split(\"\\n\") 计数，末尾换行会多算一个空元素；恰好 4096 条物理行且带末尾换行的 manifest 被错误拒绝。",
      "expected": "按物理行数执行 4096 行上限；允许 4096 条实际 YAML 行以换行符结尾，拒绝 4097 条实际行。",
      "verify": "增加带末尾换行的 4096 行 YAML 用例并确认通过；增加带末尾换行的 4097 行用例并确认返回 VALIDATION。",
      "falsify": "测试证明带末尾换行的 4096 条物理行输入通过，且 4097 条物理行输入返回 VALIDATION。"
    },
    {
      "id": "N-03",
      "severity": "P3",
      "file:line": "src/loop_graph_core/plugins/loader.py:499; docs/plugins.md:136",
      "issue": "只注册 custom loader 且没有 loader 认领无标记目录时，detect_loader 抛 VALIDATION；文档描述该情形保持 NOT_FOUND。",
      "expected": "让未认领的无标记目录返回 NOT_FOUND，或将文档承诺限定为默认注册表场景。",
      "verify": "用只含 custom loader 的注册表探测一个无标记目录，检查错误码与文档约定一致。",
      "falsify": "将文档明确限定为默认注册表，或测试证明该注册表场景实际返回 NOT_FOUND。"
    }
  ],
  "optional": [
    {
      "id": "N-03",
      "severity": "P3",
      "file:line": "src/loop_graph_core/plugins/loader.py:499; docs/plugins.md:136",
      "issue": "只注册 custom loader 且没有 loader 认领无标记目录时，detect_loader 抛 VALIDATION；文档描述该情形保持 NOT_FOUND。",
      "expected": "让未认领的无标记目录返回 NOT_FOUND，或将文档承诺限定为默认注册表场景。",
      "verify": "用只含 custom loader 的注册表探测一个无标记目录，检查错误码与文档约定一致。",
      "falsify": "将文档明确限定为默认注册表，或测试证明该注册表场景实际返回 NOT_FOUND。"
    }
  ]
}
```