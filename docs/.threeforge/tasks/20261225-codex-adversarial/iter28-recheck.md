## Verdict: adjust

## Findings

1. **P2 — 次级发布文档仍指向旧版本。** 根 [README.md](/E:/_Proj/LangGraphProj/loop-graph-core/README.md:33) 已指向 `v0.6.1`，但 [docs/README.md](/E:/_Proj/LangGraphProj/loop-graph-core/docs/README.md:11) 仍写 `0.4.0.dev0` / `v0.3.5`，[docs/usage.md](/E:/_Proj/LangGraphProj/loop-graph-core/docs/usage.md:13) 的安装命令也仍固定 `v0.3.5`。从这些页面安装会拿到旧版；建议与根 README 同步。

2. **P3 — 注入 chat 的禁用边界测试没有覆盖 `disabled` 别名。** 归一化参数化测试已覆盖 `none`、大小写和空白形式的 `disabled`；但 [test_llm_transport.py](/E:/_Proj/LangGraphProj/loop-graph-core/tests/test_llm_transport.py:478) 只验证规范值 `none` 在注入 chat 时仍禁用。实现通过共用归一化函数看起来正确，建议把此用例也参数化到 `disabled`，闭合原边界清单。

## Summary

三入口 `load_config`、`chat_from_env`、`build_llm` 共用 `_normalize_provider`，别名、大小写和首尾空白处理一致；密钥文案已限定为服务端部署条件，并说明这是部署方式而非 provider 保证。根 README、pyproject、`__version__`、`v0.6.1` tag 与 CHANGELOG 的版本关系一致。未发现代码回归。

我尝试运行相关边界用例，但 pytest 在初始化时因只读环境无法创建临时捕获文件而退出；用例没有实际执行。