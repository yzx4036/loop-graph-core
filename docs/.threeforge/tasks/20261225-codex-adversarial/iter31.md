verdict: **adjust**

findings:

1. **P1 — `scripts/drill_side_effects.py:27`**  
   **问题：** 演练可在断言条件失败时仍报告成功。  
   **证据：** `_ok()` 无条件返回 `"ok": True`，而 `main()` 只聚合这个字段；例如 `unchanged=False`、`state_advanced=True` 或 `deduped=False` 都不会让该 case 失败。损坏 JSON 用例还会把任意异常都算作预期成功。  
   **建议修法：** 每个 case 根据实际不变量计算 `ok`；损坏文件用例只捕获预期的存储异常，并验证文件仍存在且内容未变。  
   **验证方式：** 添加用例让每项不变量分别失败，确认 `all_ok` 为 false 且脚本退出码非零。当前没有针对该演练脚本的自动化测试。

2. **P2 — `docs/design/19-persistence-side-effects-adr.md:48`**  
   **问题：** 兼容矩阵称当前 reader 会拒绝未来高版本，但 `0ff99de` 中的代码尚未实现 schema reader。  
   **证据：** 该快照的 `src/loop_graph_core/store.py:647` 中，`load_state` 解析 JSON 后只检查顶层是不是 dict，然后原样返回；包含 `schema_version: 999` 的 dict 不会被拒绝。ADR §7 又说明版本信封和 reader 属于后续实现，和矩阵当前行为矛盾。  
   **建议修法：** 将矩阵明确标为未来要求，或等 reader 实现后再写成当前行为；用真实 `load_state` 调用验证高版本拒绝。  
   **验证方式：** 写入高版本 envelope fixture，确认当前文档描述与实际返回或异常一致。

3. **P2 — `scripts/drill_side_effects.py:31`**  
   **问题：** “atomic_state_write_crash_window” 没有演练 `save_state` 的原子替换窗口；幂等重放也没有覆盖进程重启或框架恢复。  
   **证据：** 原子性 case 先保存旧 state，随后直接抛异常、完全不调用第二次 `save_state`，再读回旧文件。重放 case 的去重状态保存在同进程的内存 `set` 中。  
   **建议修法：** 把此脚本明确标成概念模拟，或加入提交阶段故障注入，并通过实际 session/recover 流程和持久化的幂等服务桩验证重放。  
   **验证方式：** 在写入临时文件、替换前后注入故障，检查旧/新文件完整性；跨进程恢复后确认副作用只执行一次。

4. **P2 — `benchmarks/bench.py:117`**  
   **问题：** graph 基准由环境选择执行引擎，baseline 没记录实际引擎，读数无法可靠对比。  
   **证据：** `compile_graph()` 未传 `engine`，会按 `LOOP_ENGINE` 和 LangGraph 是否安装选择；`benchmarks/baseline.json:3-5` 只记录 Python、平台和轮数，没有引擎或依赖状态。计时本身来自运行时采样，但提交的 baseline 缺少足够来源信息来复核读数。  
   **建议修法：** 固定基准引擎，或记录实际引擎；baseline 同时记录提交标识和关键运行环境信息。  
   **验证方式：** 在装有和未装 LangGraph 的环境分别运行，确认结果标注引擎，且同一配置能复跑生成可比读数。

5. **P2 — `benchmarks/bench.py:125`**  
   **问题：** 宏基准失败时诊断和退出状态不足。  
   **证据：** 它把仓库 `src/` 和 `examples/` 加进子进程 `PYTHONPATH`，实际测的是 checkout 中的 `python -m full_demo --help` 启动；只记录 return code 和耗时，不保存 stdout/stderr，也没有 timeout。非零 return code 最终仍由 `main()` 返回 0。  
   **建议修法：** 明确这是 CLI help 启动基准；为子进程设置 timeout、记录失败诊断，并让失败状态通过结果字段或退出码清楚呈现。  
   **验证方式：** 用不可启动或超时的 CLI 做故障注入，确认基准保留诊断且结果不会显示为正常成功。

summary: **full_demo 的路径引导、不可发现时的 skip 判断和新增命令覆盖看起来合理；ADR 的兼容声明、演练的成功判定及 benchmark 可比性需要修正后再通过。**