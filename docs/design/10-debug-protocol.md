# 10 调试会话协议基类：DAP（#10）与 CDP（#13）
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 目标：把「驱动调试器取栈/变量/单步」的协议层做成框架原语，具体 debugger adapter 留在下游。
> 参考实现：bugfix-loop `src/bugfix_loop/dap.py`（272 行，已在 debugpy/fake 上验证）与 `cdp.py`。
> 状态：迭代 9 只做 DAP + 传输无关基类；CDP 在迭代 10（#13，依赖本票的基类与错误模型）。

## A. #10 DAP 客户端（`debug/dap.py`）

### 结构

```python
# loop_graph_core/debug/__init__.py   导出
# loop_graph_core/debug/dap.py
class DAPError(RuntimeError): ...

def encode_message(payload: Mapping[str, Any]) -> bytes     # Content-Length 帧
def read_message(stream: BinaryIO) -> dict | None            # 干净 EOF → None；半截帧 → DAPError

class DAPClient:
    def __init__(self, reader: BinaryIO, writer: BinaryIO, *,
                 timeout: float = 10.0, client_id: str = "loop-graph-core")
    def start(self) -> None
    def send_request(self, command: str, arguments: Mapping | None = None, *,
                     timeout: float | None = None, wait: bool = True) -> dict | int
    def take_response(self, seq: int, *, timeout: float = 0.0) -> dict | None
    def wait_event(self, event_name: str, *, timeout: float | None = None) -> dict
    # 协议助手：initialize / launch / attach / set_breakpoints / set_exception_breakpoints /
    # configuration_done / continue_ / next_ / step_in / step_out / stack_trace / scopes /
    # variables / disconnect / join
```

### 语义要点（沿用 BFL 已验证口径）

- 传输无关：`reader`/`writer` 是二进制文件对象（子进程管道、内存缓冲、socket 的 makefile 均可）。
- 后台读线程 + `Condition`：响应按 `request_seq` 关联；事件入队由 `wait_event` 消费。
- `wait=False` 返回 seq，用于 `launch` 这类 adapter 要等 `configurationDone` 才回包的场景（防死锁）；`take_response` 事后取。
- 失败一律 `DAPError`：半截帧、非 ASCII 头、非法 Content-Length、非对象 JSON、读线程异常、超时、连接关闭、请求 `success=false`。
- `disconnect` 吞掉 `DAPError/OSError` 返回 `{}`（清理路径不二次抛）。
- `client_id` 参数化（不硬编码仓库名）。
- 可选 `process: subprocess.Popen | None`：`close()` 时按序 `disconnect → join → terminate/kill`（进程清理属于基类职责，见 issue 需求）。
- 不读凭据、不打印调试器原始输出到错误信息之外的地方。

### 测试矩阵

| 用例 | 判据 |
|---|---|
| 帧编解码往返 | 多字节 UTF-8 body 长度正确 |
| 半截头 / 半截 body / 非法长度 / 非 ASCII 头 / 非对象 JSON | 各自 `DAPError`，消息可读 |
| 干净 EOF | `read_message` 返回 None |
| fake adapter 会话（内存管道） | initialize → setBreakpoints → configurationDone → 栈/变量/单步全链路 |
| 请求失败（success=false） | `DAPError` 含命令名 |
| 超时 / 连接关闭 | deadline 错误区分两者 |
| `wait=False` + `take_response` | 迟到响应可消费 |
| 事件队列 | 乱序事件按名取、取走即删除 |
| 进程清理 | 注入 fake process，close 后 terminate/kill 被调用 |
| 并发 | 两个线程同时发请求，seq 不串 |

## B. #13 CDP 客户端（`debug/cdp.py`，迭代 10）

- JSON-RPC over WebSocket。**传输可注入**：`CDPClient(ws_url, *, transport_factory=None, timeout=10.0)`；
  缺省工厂懒加载 `websocket-client`（可选 extra `cdp = ["websocket-client>=1.6"]`），缺依赖时
  `CDPError` 给安装指引。传输对象只需 `send(str)` / `recv() -> str` / `settimeout(float)` / `close()`。
- 协议逻辑与 WebSocket 实现解耦，测试用 fake transport 全覆盖：
  - `send(method, params)`：id 自增、同一连接串行（锁）、deadline 覆盖写与等响应、错误响应 `CDPError`；
  - 事件：无 `id` 的消息入队，`wait_event(method=None)` 取走（可按 method 过滤）；
  - `close()`：幂等、有界、吞 OSError；
  - 半截帧 / 非 JSON / 非对象 / 超时 / 连接关闭 → 可区分 `CDPError`。
- 错误模型：`CDPError(RuntimeError)`（与 `DAPError` 同族但不强抽公共基类，保持零依赖）。
- 测试矩阵：fake transport 全协议路径；缺依赖报错（monkeypatch import）；可选真实
  Node inspector（`node --inspect-brk`，环境缺失 skip）与真实 websocket-client 冒烟。
