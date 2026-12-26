**verdict：adjust**

**findings**

- **P0：无**
- **P1：无**
- **P2：watch 的输出与错误契约未统一。** §1 和 §7.3 规定 `--json` 下成功结果输出恰好一个 JSON 对象；但 `watch` 明确输出多行 NDJSON（§7.2、§7.4）。另外，`disk_error` 允许“致命或可恢复”，退出规则只明确 allowlist 读取或解析失败会终止；没有定义可恢复错误的处理方式，也没有为这些磁盘错误明确映射稳定的 `error.code`。[ADR 21 §1、§7.2–7.4](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:23)

**summary**

manifest 禁止 `sha256` 字段且哈希权威值只在 allowlist，自引用问题已闭环。pinned bytes 的执行保证与路径竞态的限制、威胁假设均已明确；§11 也已冻结公共返回类型字段。剩余 P2 需统一 `watch` 的 `--json` 输出例外，并补齐磁盘错误的错误码和终止规则。