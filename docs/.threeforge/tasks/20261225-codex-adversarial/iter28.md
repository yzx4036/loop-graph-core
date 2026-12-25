**verdict: adjust**

**findings:**

1. **P2 — provider 归一化在两个入口不一致**  
   **file:line:** [llm.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/llm.py:239), [llm.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/llm.py:961)  
   **问题与证据：** `load_config` 对 provider 原样比较，只接受精确小写值；`chat_from_env` 会先 `strip().lower()`。因此同一个 `" DISABLED "` 值经 `chat_from_env` 会禁用 LLM，经 `load_config` 则报非法 provider。它不会静默回落到 mock，但入口行为不一致。  
   **建议修法：** 两处共用 provider 归一化函数，或明确规定 `load_config` 只接受规范小写值。  
   **验证方式：** 为 `none`、`disabled` 加上大小写和首尾空白输入的参数化测试，验证两个入口结果一致或按文档明确失败。

2. **P2 — 部署文档把密钥不下发客户端说成了 provider 的固有行为**  
   **file:line:** [llm.py](/E:/_Proj/LangGraphProj/loop-graph-core/src/loop_graph_core/llm.py:18)  
   **问题与证据：** 文档称指向自有网关或官方端点时由服务端托管、API key 不下发客户端；但 core 不区分客户端和服务端，`chat_from_env` 可从当前进程环境读取 key，transport 会把它放入请求认证头（`llm.py:796, 871, 976-984`）。这只有在 transport 部署于服务端时才成立。  
   **建议修法：** 将描述限定为“服务端运行 core 并调用网关/官方端点时，可避免把供应商 key 下发到用户端”，说明这是部署方式，不是 provider 保证。  
   **验证方式：** 对照文档与 `chat_from_env`、两个 transport 的请求头实现，确认文案限定了运行位置和密钥边界。

3. **P2 — 发布周边文档仍指向旧版本**  
   **file:line:** [pyproject.toml](/E:/_Proj/LangGraphProj/loop-graph-core/pyproject.toml:7), [README.md](/E:/_Proj/LangGraphProj/loop-graph-core/README.md:28)  
   **问题与证据：** 目标 tag、`pyproject.toml` 的 `version`、`__version__` 和 CHANGELOG 都是 `0.5.0`，但 pyproject 注释仍称“0.4 线”，README 安装命令仍固定 `v0.3.5`，并在 README 第 91 行称当前发布版为 `v0.3.5`。  
   **建议修法：** 同步更新开发线注释、安装示例和“当前已发布”说明；若保留旧 tag，标成历史示例。  
   **验证方式：** 检查 `v0.5.0`、`pyproject.toml`、`__version__`、CHANGELOG 与 README 发布指引一致。

4. **P2 — 新增测试未覆盖几个关键边界**  
   **file:line:** [test_llm_transport.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_llm_transport.py:431)  
   **问题与证据：** 现有新增测试覆盖了精确小写的 `none`/`disabled`、无 key 禁用和直接构造 `DisabledLLM`；尚未验证 `load_config({})` 的默认 mock 行为、带注入 `chat` 时 `none`/`disabled` 仍坚持禁用、`none` 配置带 key 时错误信息不包含 key，以及两入口对大小写/空白的差异。  
   **建议修法：** 补充这些边界测试，尤其覆盖“显式禁用优先于注入 transport”和默认配置不变。  
   **验证方式：** 补测后运行 `tests/test_llm_transport.py`。

**summary:** `none`/`disabled` 的正常路径会明确快速失败，不要求 key，也不会回落 mock；建议合并前修齐 provider 归一化与发布文档，并补上列出的边界测试。