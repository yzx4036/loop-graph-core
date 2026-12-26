**Verdict：adjust**

**Findings**

- **P0：无**
- **P1：无**
- **P2：watch 输出约定在文本模式仍有冲突。** `--json` 下的 NDJSON 例外和参数越界时输出单个 JSON 对象已写明（§7.3）；但无 `--json` 时，§7.3 规定成功输出文本、错误写 stderr，而 §7.4 规定 watch 事件（包括 `disk_error`）输出到 stdout 的 NDJSON。需明确 watch 事件流是否始终为 NDJSON，以及无 `--json` 时运行期错误如何输出。[§7.3](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:265) [§7.4](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:306)
- **P2：CLI 的 `disk_error` 规则已统一，manager 的致命磁盘错误码映射未写明。** CLI 已明确 allowlist 不可读或不可解析 → `VALIDATION`，校验漂移 → `INTEGRITY`；两类错误都发 `disk_error`、随后发 `done(ok:false)`，退出码为 1（§7.4）。但 `manager.watch()` 只规定致命磁盘错误发 `sync_error` 和 `done(ok:false)` 后结束，没有明确这些磁盘原因对应的稳定 `code`，也未定义“致命”的同一判定范围。[§7.4](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:316) [§7.4](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:327) [§7.4](E:/_Proj/LangGraphProj/loop-graph-core/docs/design/21-plugin-system-adr.md:337)