# 定向复审结论：**no-go**

F-02、F-04 和 O-01 已闭环。F-01、F-03、F-05 仍有可复现的边界问题；另有一项公开 API 行为兼容风险。

### 逐项结论

- **F-01：未完全闭环。** 标准入口文件的目录与直接文件检查已统一。但非标准文件会在检查父目录标记前进入自定义 loader 探测（[loader.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/loader.py:191)）。之后，allowlist 显式 format 路径会吞掉 `detect_plugin_format` 抛出的所有 `PluginError`，包括多入口冲突，再调用自定义 loader（[manager.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manager.py:237)）。因此，自定义 loader 认领 `custom.marker` 时，即使同目录同时有 `plugin.py` 和 `plugin.yaml`，仍可能从 `custom.marker` 启用并通过后续 sync；目录入口本身却会因冲突失败。唯一入口规则尚未覆盖自定义直接文件与 allowlist root 的完整路径。

- **F-02：已闭环。** 无内置标记目录会探测全部注册 loader；多个匹配返回 `VALIDATION`，无匹配仍返回 `NOT_FOUND`。新增测试覆盖默认 loader 与自定义 loader 共存的 inspect、enable、sync、reload，并覆盖歧义拒绝。

- **F-03：部分闭环，仍有 Windows 安全缺口。** manifest 和模板均改走同一 fd 读取 helper，包含 no-follow 尝试、fstat 和 post 检查。但 Windows 分支没有 `O_NOFOLLOW` 时，`_stat_identity` 在 `st_ino == 0` 时退化为设备、大小、mtime 和 mode 比较；这些字段相同不代表是同一文件。攻击者可在 preflight 后把路径换成指向包外、元数据相同的链接，打开后再恢复原文件，使 fd 检查与 post 检查都通过，包外字节仍可能被 pin。Python 文档也说明 `st_ino` 只在非零时唯一标识文件，Windows file index 仅“可用时”返回。[Python `os.stat_result` 文档](https://docs.python.org/3.12/library/os.html#os.stat_result)

  新测试覆盖模板路径的 symlink swap，但没有覆盖 manifest 路径，也没有覆盖 Windows 上无稳定 inode、且外部文件元数据刻意匹配的情况。

- **F-04：已闭环。** manifest/template 读取有单文件上限并最多读取 `max+1` 字节；引用文件数、节点数、包总字节、YAML 行数和容器深度均有限制。JSON 递归溢出映射为 `VALIDATION`，condition 递归有深度检查。边界测试覆盖文件大小、包总量、节点和深层 YAML/JSON/condition。YAML 行数上限本身没有对应测试，见 optional。

- **F-05：未完全闭环。** 显式 format 的注册表分派、未知格式和格式不匹配校验已加入。但 sync 对 `rolled_back` 记录的跳过判断仍只比较 `(path, sha256)`（[manager.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/manager.py:1119)）。复现：声明式包的 allowlist format 写成 `python`，sync 失败后把 format 改为 `declarative`，再 sync；因为路径和 SHA 未变，记录仍被跳过，无法按修正后的格式重试。现有测试没有覆盖“失败后只修正 format”的流程。

- **O-01：已闭环。** JSON 解析通过 `object_pairs_hook` 拒绝重复 key，测试覆盖顶层和嵌套对象，文档也说明了该行为。

### 新发现

`detect_plugin_format` 已从公开包导出。当前版本对已有目录但无内置标记的路径抛出 `VALIDATION`，而基线代码会返回 `"python"`；`PythonPluginLoader.can_load` 对此类目录也从 `True` 变为 `False`。`detect_loader` 保持了无匹配时的 `NOT_FOUND`，但这不保留上述公开调用的旧行为。ADR 20 要求既有公开输入语义保持兼容；建议把面向 custom loader 的内部 tri-state 探测与公开 API 的兼容行为分开。相关实现见 [loader.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/plugins/loader.py:226)。

主线提供的门禁结果本轮未重复运行。

```json
{
  "verdict": "no-go",
  "resolved": ["F-02", "F-04", "O-01"],
  "remaining_must_fix": [
    {
      "id": "F-01",
      "severity": "P2",
      "file:line": "src/loop_graph_core/plugins/loader.py:191; src/loop_graph_core/plugins/manager.py:237",
      "issue": "非标准直接文件在自定义 loader 探测前不检查父目录入口标记；allowlist 显式 format 又吞掉所有 detect_plugin_format 错误，因此含多个内置标记的目录仍可能经自定义直接文件路径启用和 sync。",
      "expected": "同目录唯一入口标记约束覆盖自定义直接文件和 allowlist root；只允许对确实无内置标记的 custom 路径忽略格式探测结果。",
      "verify": "注册认领 custom.marker 的 loader，在同目录创建 plugin.py、plugin.yaml、custom.marker；目录和直接文件 inspect/enable 均应以 VALIDATION 失败，且不得写入或通过该 allowlist 条目 sync。",
      "falsify": "测试证明该场景在 direct-file enable、allowlist root sync/reload 中均会 fail closed，且 custom-only 无标记目录仍可正常加载。"
    },
    {
      "id": "F-03",
      "severity": "P1",
      "file:line": "src/loop_graph_core/plugins/declarative.py:1235",
      "issue": "Windows 无 O_NOFOLLOW 时，st_ino 为 0 的身份检查退化为可匹配的 size/mtime/mode 等元数据；同元数据的包外文件可在 open 竞态中被读入，恢复原路径后 post 检查仍可能通过。",
      "expected": "Windows 打开与身份校验必须使用稳定的句柄文件 ID 并安全处理 reparse point；没有可靠身份时应 fail closed。",
      "verify": "在 Windows 或模拟无稳定 inode 的平台测试中，preflight 后将 manifest 和模板路径换成指向包外、大小/mtime/mode 相同的目标，再恢复路径；读取必须拒绝且不能返回包外字节。",
      "falsify": "平台测试证明 no-follow/reparse 保护或稳定句柄身份能够拒绝上述同元数据竞态。"
    },
    {
      "id": "F-05",
      "severity": "P2",
      "file:line": "src/loop_graph_core/plugins/manager.py:1119",
      "issue": "rolled_back 的 failed_entry 只比较 path 和 sha256；修正 allowlist format 但保持 path/hash 后，sync 仍把新条目当作同一失败条目跳过。",
      "expected": "失败条目身份纳入 format，或跳过判断同时比较记录中的 format 与当前 allowlist format。",
      "verify": "先用错误 format 对有效插件 sync 产生 VALIDATION，再只修正 allowlist format 并 sync；应成功应用新条目而非 skipped。",
      "falsify": "测试证明 format 变化会使之前的失败条目失效并触发重新读取、加载。"
    }
  ],
  "new_findings": [
    {
      "id": "N-01",
      "severity": "P2",
      "file:line": "src/loop_graph_core/plugins/loader.py:226",
      "issue": "公开 detect_plugin_format 对已有无标记目录从返回 python 改为抛 VALIDATION；PythonPluginLoader.can_load 对相同输入也从 True 改为 False，改变了旧调用方可观察到的行为。",
      "expected": "保留公开 API 的既有语义，并由内部注册表探测处理 custom loader；若确需新语义，应提供新的显式 API 或取得兼容契约批准。",
      "verify": "对空的已存在目录比较旧行为契约和当前直接调用 detect_plugin_format、PythonPluginLoader.can_load 的结果，并增加兼容回归测试。",
      "falsify": "ADR 20 或已批准的公开 API 契约明确排除此输入语义，或已批准这项行为变更。"
    }
  ],
  "optional": [
    {
      "id": "O-02",
      "severity": "P3",
      "file:line": "tests/test_plugins_declarative.py:1320",
      "issue": "新增测试没有直接覆盖 YAML 行数上限；当前深层 YAML 用例行数远低于 4096，删除行数检查也不会被现有测试发现。",
      "expected": "增加超过上限的 YAML 行数用例，并最好覆盖恰好上限的边界。",
      "verify": "检查超限 manifest 返回 VALIDATION，边界 manifest 按约定通过。",
      "falsify": "现有其他测试已覆盖 YAML 行数上限的超限和边界行为。"
    }
  ]
}
```