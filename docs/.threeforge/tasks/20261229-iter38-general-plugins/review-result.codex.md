审查结论是 **no-go**，发现 5 项需修复问题。已知门禁通过；本次未重复运行测试。

我尝试创建 `review-result.md` 和 `verdict.json`，但只读工作区的提升写权限请求返回 `approval request failed`，所以文件尚未落盘。下面附上两份完整内容；现有工作区改动未触碰。

### review-result.md

```markdown
# Codex 对抗审查：21c7312

## 结论

**no-go**。已知门禁结果为 pytest 1375 passed / 34 skipped，ruff、mypy、check-compatibility、check-demo-sync 全通过；本审查未重复运行测试。仍有下列运行时分派和声明式读取安全问题，门禁结果无法覆盖它们。

## Findings

### F-01 — P1：直接传入入口文件时绕过包内格式冲突检查

**文件**：src/loop_graph_core/plugins/loader.py:163-167；src/loop_graph_core/plugins/declarative.py:1110-1116

**问题**：目录路径会检查 plugin.py、plugin.yaml、plugin.json 是否冲突；入口文件路径只按文件名选 loader，不检查同目录的其他入口。对同时含 plugin.yaml 和 plugin.json 的目录，enable(..., path / "plugin.yaml") 可成功并把目录根写入 allowlist；后续 sync/reload 按根目录重新检测时才因多入口报 VALIDATION。传 plugin.py 也有同类不一致。

**证据**：detect_plugin_format 的 file 分支在看到 plugin.yaml/plugin.json 后直接返回 declarative；声明式根解析对 file 分支只选 raw.name。allowlist 保存的是 loaded.root，因而后续操作走不同检测路径。

**修复建议**：无论调用方传目录还是入口文件，先规范到包根，再统一检查所有格式标记并拒绝多入口。

### F-02 — P1：混合注册表下自定义目录 loader 被 Python 默认回退抢先选中

**文件**：src/loop_graph_core/plugins/loader.py:150-163,385-391

**问题**：没有 plugin.py/plugin.yaml/plugin.json 的目录会被 detect_plugin_format 默认分类为 python。detect_loader 随即返回 PythonPluginLoader，不再询问其他 loader.can_load。于是 loaders=[*default_loaders(), custom_loader] 下，自定义 manifest 目录无法通过自定义 loader 检测；显式自定义文件路径即使首次可加载，allowlist 保存根目录后也可能在 sync/reload 被重新判成 Python。

**证据**：builtin format 命中会在 can_load 匹配列表构建前提前 return；目录无固定标记时返回值仍是 python。

**修复建议**：区分“明确命中固定内置标记”和“没有可识别标记”；后者先完整询问注册 loader 的 can_load，再在唯一匹配时选择 loader，多匹配时失败关闭。

### F-03 — P1：声明式文件预检与 read_bytes 之间存在符号链接竞态

**文件**：src/loop_graph_core/plugins/declarative.py:1188-1198,1207-1218,1224-1248

**问题**：代码在读前、读后检查 lstat/realpath，但实际读取使用 path.read_bytes()。有写入插件目录权限的并发方可以在预检后暂时把 manifest/template 路径换成指向根外文件的符号链接，等 read_bytes 打开后再恢复原文件；后检看到原 inode 和元数据，竞态不被发现。模板字节随后进入 pinned generation，声明式节点可把读到的内容输出到图状态。

**证据**：读取使用路径重新打开文件；预检与后检不是对同一个已打开文件描述符做身份校验，也没有禁止跟随重解析点的打开操作。

**修复建议**：用不跟随符号链接/重解析点的文件句柄读取，在同一句柄上用 fstat 校验预检身份并读取；同时验证最终路径仍指向该句柄对应的文件。对平台差异做明确处理，不能只依赖读前读后路径快照。

### F-04 — P2：manifest 和模板输入没有大小或结构深度上限

**文件**：src/loop_graph_core/plugins/declarative.py:502-515,1184-1218

**问题**：manifest 与每个引用模板都无上限地 read_bytes；JSON/YAML、条件树和节点列表也没有深度、数量或总字节预算。仅 inspect/list 就会把大文件读入内存并生成多份解码/解析对象；深层 JSON/YAML 可触发 RecursionError。CLI 的兜底会把未分类异常报成 RELOAD_FAILED，极大输入还可能直接耗尽进程内存。

**证据**：decode 直接调用 json.loads 或递归 YAML 子集解析；manifest/template 读取都没有先后限额。

**修复建议**：定义单文件、包总字节数、节点数和递归深度上限；读取时按限额截断/拒绝，超限稳定映射为 VALIDATION。

### F-05 — P2：allowlist 的 format 被读写但不参与选择或一致性校验

**文件**：src/loop_graph_core/plugins/manager.py:384-393,1068-1072

**问题**：allowlist 接受任意非空 format 字符串并写回，但 sync 只按 path 调用 _loader_for_path，忽略 entry.format。format 写成 declarative 的 Python 包或未知 loader id 都不会因字段不一致而失败，仍可能由路径检测选出其他 loader。format 当前既不是可靠的分派依据，也不是受校验的元数据。

**证据**：_AllowEntry.format 在 sync 加载路径没有读取；旧格式无 format 与新格式有 format 走完全相同的路径检测。

**修复建议**：保留旧条目无 format 时的自动检测兼容；条目明确给出 format 时，按注册表查 loader 并要求 read_pinned 结果格式一致，未知或不匹配时以稳定 VALIDATION 错误失败。

## 建议补充的反例

- 目录含两个声明式 manifest 时，分别以目录、plugin.yaml、plugin.json、plugin.py 路径运行 inspect/enable/sync/reload，结果应一致失败。
- 将自定义 loader 与 default_loaders() 合并注册，覆盖自定义目录的 enable 后 sync/reload。
- allowlist format 与磁盘实际入口不一致、未知 format id、旧条目缺失 format 三种情况。
- 超大 manifest/template、超深 YAML/JSON/condition，以及声明式读取过程中的临时 symlink swap。
- JSON 重复对象键应拒绝还是 last-wins：补测试并在文档明确契约。
```

### verdict.json

```json
{
  "verdict": "no-go",
  "must_fix": [
    {
      "id": "F-01",
      "severity": "P1",
      "file": "src/loop_graph_core/plugins/loader.py:163-167",
      "issue": "Direct entry-file paths skip same-directory format conflict detection and can write an allowlist path that fails on later directory-based sync/reload.",
      "expected": "Directory and direct-file inputs for one package enforce the same unique-entry rule before loading.",
      "verify": "Test mixed plugin.yaml/plugin.json and plugin.py/plugin.yaml packages through direct-file inspect, enable, then sync/reload; all direct and directory forms must reject consistently.",
      "falsify": "A regression test demonstrates that direct-file inputs already inspect sibling markers and that a successful enable cannot later fail solely because sync resolves the saved root differently."
    },
    {
      "id": "F-02",
      "severity": "P1",
      "file": "src/loop_graph_core/plugins/loader.py:150-163,385-391",
      "issue": "An unmarked directory is classified as Python before custom loaders are asked, so custom loaders cannot coexist reliably with the built-in registry.",
      "expected": "Directories without a recognized built-in marker are offered to every registered can_load implementation; ambiguous matches fail closed.",
      "verify": "Register default_loaders() plus a custom loader for a custom-only directory and verify enable, sync_from_disk, and reload all use the custom loader.",
      "falsify": "A regression test shows a custom loader in a registry containing PythonPluginLoader is selected for an unmarked custom directory through the full lifecycle."
    },
    {
      "id": "F-03",
      "severity": "P1",
      "file": "src/loop_graph_core/plugins/declarative.py:1188-1198,1207-1218",
      "issue": "Path-based read_bytes calls can follow a transient symlink swapped in after preflight and restored before postflight, pinning bytes from outside the package.",
      "expected": "The exact bytes read come from a no-follow opened file whose identity is checked through the same handle; transient symlink swaps cannot read outside the package.",
      "verify": "Use a deterministic read hook/barrier to swap a referenced template to an outside symlink after preflight; the read must fail with PATH_ESCAPE or INTEGRITY and must never pin/output the outside contents.",
      "falsify": "A platform-level test proves the current read operation opens with no-follow/reparse-point protection and verifies the opened handle identity, so a path swap cannot redirect the read."
    },
    {
      "id": "F-04",
      "severity": "P2",
      "file": "src/loop_graph_core/plugins/declarative.py:502-515,1184-1218",
      "issue": "Manifest/template bytes and recursive parse structures have no resource limits, allowing inspect/list/validate to exhaust memory or raise unclassified recursion failures.",
      "expected": "Manifest, template, package-total, node-count, and nesting limits reject oversized/deep inputs as stable VALIDATION errors before unbounded allocation.",
      "verify": "Add oversized manifest/template and deeply nested YAML/JSON/condition cases; each returns VALIDATION promptly without excessive memory use.",
      "falsify": "Documented and enforced external resource limits already bound these reads and parser structures, and the boundary tests demonstrate stable VALIDATION responses."
    },
    {
      "id": "F-05",
      "severity": "P2",
      "file": "src/loop_graph_core/plugins/manager.py:384-393,1068-1072",
      "issue": "The optional allowlist format field is accepted and persisted but ignored during sync loader dispatch and format consistency checks.",
      "expected": "Legacy entries without format keep path auto-detection; explicit format entries select a registered loader and reject unknown or mismatched actual formats.",
      "verify": "Test missing, correct, unknown, and mismatched format values against sync/reload; only the legacy missing-field and matching registered-format cases should load.",
      "falsify": "The contract explicitly defines format as non-authoritative display metadata and tests/docs confirm path-only dispatch, in which case the field should be renamed/documented to avoid implying authority."
    }
  ],
  "optional": [
    {
      "id": "O-01",
      "severity": "P3",
      "file": "src/loop_graph_core/plugins/declarative.py:509-515",
      "issue": "JSON duplicate object keys are silently collapsed by json.loads, unlike duplicate YAML mapping keys which are rejected.",
      "suggestion": "Choose and document strict duplicate-key behavior; if strict, decode with an object_pairs_hook that rejects duplicates."
    }
  ]
}
```