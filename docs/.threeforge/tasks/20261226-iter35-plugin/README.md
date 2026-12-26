# 迭代 35 三锻与 Codex 对抗证据（#72 插件系统与热插拔）

> 日期：2026-12-26 · main 规划/验收 + coder 实现 + Codex 只读对抗，ADR 与实现均独立审查并收敛。

## ADR 21 方案审查
| 轮次 | 证据 | verdict | 修复 |
|---|---|---|---|
| 初轮 | `adr21-review.md` | adjust | 6 个 P1 + 3 个 P2：执行时点、路径/哈希、无沙箱措辞、控制面、构图快照、并发仲裁、CLI/watch、冻结面 |
| 复检 1 | `adr21-recheck.md` | adjust | manifest 哈希自引用、pinned-bytes/路径竞态边界、watch 与错误码、返回类型字段 |
| 复检 2 | `adr21-final.md` / `adr21-final2.md` | adjust | `--json` 例外、NDJSON watch、disk_error 稳定码与终止规则 |
| 定稿 | `docs/design/21-plugin-system-adr.md` | 已接受 | 无 P0/P1/P2 |

## 实现审查
| 轮次 | 证据 | verdict | 修复 |
|---|---|---|---|
| 初轮 | `impl-review.md` | adjust | P1 `test` 先执行后校验哈希；P1 reload 写盘失败内存已切换；6 个 P2 |
| 复检 1 | `impl-recheck.md` | no-go | P1 同步旧快照可重新启用已停用插件；3 个 P2 |
| 复检 2 | `impl-final.md` | no-go | P1 独立 CLI 最后检查到提交窗口；manifest 优先级、静态 permissions、list 元数据串线 |
| 复检 3 | `impl-final2.md` | adjust | 部分 allowlist 快照锁外读取、静态 `**kwargs` 绕过 |
| 终检 | `impl-final3.md` | **PASS（无 P0/P1/P2）** | 跨进程 `allowlist_lock` 可重入、覆盖所有 allowlist 读-改-写；静态 `**kwargs` 拒绝 |

## 门禁
- `ruff==0.17.8 check .` → All checks passed
- `mypy==2.5.0 src` → Success（44 files）
- `python scripts/check-compatibility.py` → compatibility ok（baseline 0.7.0, 33 modules）
- `python -m pytest -q` → **1333 passed, 34 skipped**
