# 全面缺口审计 · 合并结果（2026-12-22）

> 审计基线：`c2097ec`（审计期间有提交，结论以此为准）
> 来源两份，原文归档在本目录：
> - `audit-codex.md`（Codex 对抗审计；`audit-codex.fixed.md` 为编码恢复版）· 24 条
> - 独立子代理审计（同宿主，general）· 17 条
> 去重后合计 42 条（含 1 条已修复）。编号沿用原报告，便于追溯。

## 核实状态

| 标记 | 含义 |
|---|---|
| ✅ 已复现/已读码确认 | main 亲自复跑或读码确认 |
| ⏳ 待复现 | 只有静态/单方证据，未亲跑 |
| 🔧 已修 | 已提交修复 |

main 本轮抽验：C01 ✅🔧、C02 ✅、C05 ✅、G01 ✅、G03 ✅；G02 本轮未复现（标 ⏳，其尾点别名结论仍待验）。

## 汇总

| 级别 | 数量 | 说明 |
|---|---:|---|
| 🔴 阻断 | 1 | C01（已修） |
| 🟠 重要 | 16 | 影响正确性 / 商业可用性 |
| 🟡 建议 | 25 | 可靠性、治理、生态 |
| 合计 | 42 | |

## 🟠 重要

| ID | 来源 | 核实 | 摘要 |
|---|---|---|---|
| C02 | Codex | ✅ | 线程锁两阶段各自使用完整 timeout，总等待可达约 2× |
| C03 | Codex | ⏳ | `failure.json` 同时是「尽力保存的诊断」与「恢复授权」 |
| C04 | Codex | ⏳ | 并行恢复白名单校验对象不统一（失败节点 vs 重放源） |
| C05 | Codex | ✅ | `run_cmd` 违背自身错误模型（`ValueError: embedded null character`） |
| T01 | Codex | ⏳ | 覆盖率总门禁（70%）无法阻止单模块低覆盖（toolkit/repo 29%） |
| T02 | Codex | ⏳ | CDP extra 没有独立安装与执行作业 |
| T03 | Codex | ⏳ | release 工作流不依赖同一提交的 CI 成功 |
| D01 | Codex | ⏳ | 03-interfaces 未覆盖 decision / observability / errors 完整章节 |
| P01 | Codex | ⏳ | 同一版本号（0.3.5）对应两套源码（tag 与 HEAD 差 23 文件） |
| P02 | Codex | ⏳ | CI 只测 editable 安装，未验最终 wheel |
| P03 | Codex | ⏳ | release 允许版本不匹配与已有文件跳过 |
| S01 | Codex | ⏳ | 通用命令执行器缺少完整的资源边界 |
| G01 | 独立 | ✅ | invoke 入口校验把 `phase`/`events` 当未知键，resume 必失败 |
| G02 | 独立 | ⏳ | Windows thread_id 未拒绝保留设备名与尾点（本轮 `nul` 未复现超时） |
| G03 | 独立 | ✅ | Windows 无锁纯读令写者 `os.replace` 抛 PermissionError，state 丢失 |
| G04 | 独立 | ⏳ | 成功后快照失败，线程停在可再次 resume 的旧状态，重试重复执行业务节点 |
| G05 | 独立 | ⏳ | `revert_patch` 无漂移检测，静默覆盖 apply 之后的外部修改 |

## 🟡 建议

C06 进程内锁注册表生命周期 · C07 原子替换与断电持久性需分开声明 · T04 LangGraph 仅单平台单版本 · T05 skip 数量与必跑用例约束 · T06 时间敏感测试需高负载验证 · D02 版本叙述交叉 · D03 迁移指南需补并行恢复全部副作用条件 · D04 缺发布维护闭环 · P04 extras 实际可安装性未建完整证据 · S02 凭据与日志控制需统一数据分类规范 · S03 路径安全需扩展到持久化对象生命周期 · M01 持久化数据格式长期演进与升级验收 · M02 外部副作用交付语义与故障演练 · G06 `recoverable_phases` 缺省语义在 session 与 entry 相反 · G07 LangGraph 适配器对同一批次重复落定（reducer 多次调用）· G08 多个「先无界缓冲、后检查上限」摄取路径 · G09 subscription CLI 通道与 HTTP 契约不一致 · G10 注入 env 被当成子进程完整环境 · G11 `chat_from_env(env=)` 只对部分配置生效 · G12 `decision._parse_payload` 漏捕 RecursionError · G13 `DagSpec.from_dict` 静默忽略未知键 · G14 LLM transport repr 带出 api_key · G15 文档漂移簇（已删 demo / 不存在测试 / 过时读数）· G16 供应链与依赖更新不在计划 · G17 wheel 把 `full_demo` 作为顶层包分发

## 两份报告的未覆盖维度（共同）

真实 LangGraph / Linux / macOS 实机、远端 CI 历史、PyPI publisher 与真实发布、真实外部集成（OpenCode server、浏览器 CDP、debug adapter）、sdist 与各 extras 的网络安装、磁盘满/权限拒绝真实故障注入、长时间浸泡与完整渗透、仓库外部成熟度原文。
