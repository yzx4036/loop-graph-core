# Codex 对抗审计（迭代 28 / 29 / 30 / 31 / 34）

> 日期：2026-12-25/26 · 方式：每迭代单独 `codex exec --sandbox read-only`，独立输出 verdict/findings；每轮 findings 修复后按迭代复跑。
> 证据文件：`iterXX.md`（初轮） / `iterXX-recheck.md`、`iterXX-final*.md`（复检）。

## 结论汇总

| 迭代 | 范围 | 票 | 初轮 verdict | 修复提交 | 最终 verdict | 备注 |
|---|---|---|---|---|---|---|
| 28 | `9bf9ceb..6cf9b3b` | #68 | adjust | `2d670f2` + 收尾 | PASS（P3 级额外测试补齐） | provider 归一化三入口一致；文档版本同步；`none`/`disabled` 优先于注入 chat |
| 29 | `a95b1c4..867436b` | #69/#43 | adjust | `2d670f2` + 收尾 | **PASS（无 P0/P1/P2）** | 上游模式拒绝 demo/空白 token；JSON 递归脱敏含 Unicode/孤立 surrogate；新增 19 条网关安全测试 |
| 30 | `867436b..87ba369` | #44 | **no-go** | `2d670f2` + 收尾 | **PASS（无 P0/P1/P2）** | 租户 ID 小写 ASCII；`repo_lock_dir` 防链/逃逸 + 直接测试 |
| 31 | `c22c932..0ff99de` | #45/#54/#70 | adjust | `2d670f2` + 收尾 | PASS（仅负路径测试粒度补齐） | 演练真实不变量；benchmark 记录 engine/commit/macro 超时诊断 |
| 34 | `0ff99de..1abda84` | #71 | adjust | `2d670f2` + 收尾 | **PASS（无 P0/P1/P2）** | v0/v1 判别边界、写保护语义复用、`safe_path` 根异常包装 |

## 关键修复
- **迭代 30 P1（no-go）**：`validate_tenant_id` 限制小写 ASCII，杜绝 `Acme`/`acme` 在大小写不敏感文件系统上的别名共享。
- **迭代 29 P1**：`GatewayConfig.__post_init__` / `from_env` 拒绝上游模式使用公开 demo token 或空白 token；新增 `tests/test_managed_gateway.py`。
- **迭代 31 P1**：`scripts/drill_side_effects.py` 每个 case 按真实不变量计算 `ok`；新增 `tests/test_drill_side_effects.py`、`tests/test_benchmark.py`。
- **迭代 34 P1/P2**：写前复用完整语义校验、v0 业务 `schema_version` 冲突规则收窄与文档统一、`safe_path` 根路径异常统一。
- **迭代 28 P2**：`_normalize_provider` 统一 `load_config` / `chat_from_env` / `build_llm`；发布文档版本同步。

## 门禁
- 全量：`python -m pytest -q` → 1192 passed, 34 skipped（0 failed）
- `python -m ruff check .` → All checks passed
- `python scripts/drill_side_effects.py` → `all_ok: true`
- `python benchmarks/bench.py --smoke` → `macro_ok: true`
