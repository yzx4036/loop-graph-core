"""统一异常层级：框架异常根与分类标记。

所有框架自有的异常最终都继承 `LoopGraphError`，并按失败性质挂上一个
分类标记（多继承 mixin，本身不定义方法、不加状态）：

- `ConfigFailure`：配置、声明、规格与调用参数错误；
- `ExecutionFailure`：图 / 工具 / 补丁 / 采样等运行时执行失败；
- `ProtocolFailure`：调试与传输协议失败（DAP / CDP）；
- `StorageFailure`：存储、锁、会话、工件与存储路径守卫失败；
- `ExternalServiceFailure`：外部服务失败（LLM transport、provider 登录）。

兼容承诺：现有异常的类名与第一基类（`ValueError` / `RuntimeError` 及其
框架内父类）保持不变，旧的 `except ValueError` / `except RuntimeError` /
`except LLMError` 等写法继续有效；分类只是额外基类。完整映射与迁移说明
见 `docs/design/design-freeze.md` §3-D。
"""

from __future__ import annotations


class LoopGraphError(Exception):
    """框架自有异常的根：`except LoopGraphError` 可兜住全部框架异常。"""


class ConfigFailure(LoopGraphError):
    """配置、声明、规格或调用参数错误（输入本身不合法）。"""


class ExecutionFailure(LoopGraphError):
    """运行时执行失败（图执行、工具循环、补丁落地、指标采样）。"""


class ProtocolFailure(LoopGraphError):
    """调试 / 传输协议失败（DAP、CDP 的消息与连接）。"""


class StorageFailure(LoopGraphError):
    """存储失败（线程目录、锁、会话、工件、存储路径守卫）。"""


class ExternalServiceFailure(LoopGraphError):
    """外部服务失败（LLM transport、provider 登录后端）。"""
