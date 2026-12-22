# 08 Provider 登录验证（不读凭据 · 多 provider 可扩展）
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 目标：下游在调用 LLM provider 之前判断「该 provider 是否已登录 / 订阅可用」，
> 全程**不读取凭据**。来源：GitHub #1（下游 bugfix-loop #28 提出，所有衍生项目共用）。
> 状态：0.3 迭代 8。基线实测 2026-12-20（Windows，OpenCode 新版）。

## 1. 事实基线（实测，不是推测）

- 新版 OpenCode 把凭据存进数据库，`auth.json` 已不存在；可用的判定面是
  `opencode auth list` 的表格（Integration / Label / Source），**不含 secret**。
- 实测输出**无表头**，列之间是 **2 个以上空格**（不是制表符）：
  `OpenCode Go       OpenCode Go                 stored`
- **同一 provider 可多行**：DeepSeek 同时有 `stored` 与 `environment` 两行。
- **Integration 名可含空格**（"OpenCode Go"），不能按 `split()` 取列。
- Windows 上 `opencode` 是 `.cmd` / `.ps1` 垫片：`subprocess` 直接调 `opencode`
  会 `FileNotFoundError`，需 `shutil.which` + PATHEXT 解析；`.cmd` 必须经 `COMSPEC`。
- 输出非凭据；但仍**绝不把原始输出写进错误、日志或返回值**。

## 2. 公共 API（`loop_graph_core.provider_login`）

```python
from loop_graph_core.provider_login import (
    Integration, ProviderLoginStatus, ProviderLoginError,
    list_integrations, provider_login_status, require_provider_login,
    normalize_provider, register_backend, default_backends, LoginBackend,
)

@dataclass(frozen=True)
class Integration:
    integration: str   # 原始集成名（"OpenCode Go"）
    label: str         # 展示名（"OpenCode_gmail"）
    source: str        # "stored" | "environment" | 其他
    backend: str       # 来源后端名（"opencode"）
    @property
    def normalized(self) -> str: ...
    def to_dict(self) -> dict: ...

@dataclass(frozen=True)
class ProviderLoginStatus:
    provider: str             # 归一化查询名
    logged_in: bool
    source: str | None        # 命中的 source
    integration: str | None   # 命中集成的原始名
    label: str | None
    backend: str | None
    error: str | None         # CLI 缺失/超时/失败：logged_in=False + 可操作说明
    def to_dict(self) -> dict: ...

def list_integrations(env=None, *, backends=None) -> list[Integration]
def provider_login_status(provider, env=None, *, backends=None) -> ProviderLoginStatus
def require_provider_login(provider, env=None, *, backends=None) -> ProviderLoginStatus
    # 未登录时抛 ProviderLoginError（消息含可操作指引，不含原始输出）
```

`env` = 完整环境映射（缺省 `os.environ`）；它同时用于配置读取与子进程环境。

## 3. 归一化与匹配

- `normalize_provider(name)`：`strip → lower → [\s_.]+ 折叠为 '-' → 合并连续 '-'`。
- **精确匹配**，不是前缀/包含：`opencode` ≠ `opencode-go`；
  `opencode-go` == "OpenCode Go" == `OpenCode_Go`。
- 同一 provider 多行时，**在同一后端内**按来源优先级：`stored` → `environment` → 其余第一条。
- `AVAILABLE_SOURCES = frozenset({"stored", "environment"})`：只有这两个来源算已登录。

## 4. 扩展点（多 provider 的设计）

```python
class LoginBackend(Protocol):
    name: str
    def list_integrations(self, env: Mapping[str, str]) -> list[Integration]: ...
```

- 内置后端：`OpenCodeAuthBackend`（`name="opencode"`，读 `opencode auth list`）。
- 下游接入新 provider / 新凭据来源 = **新写一个 backend**（如其他 CLI 的 auth 面），
  核心函数不动；可用 `register_backend()` 全局注册，或单次调用 `backends=[...]` 覆盖。
- 聚合顺序 = `backends` 顺序；同一 provider 命中先到者：**先按后端顺序找到第一个含匹配项的后端，再在该后端内部按来源优先级选行**（跨后端不比较 source，例如后端 A 的 `environment` 优先于后端 B 的 `stored`）。
- provider 名的归一化是唯一匹配规则，别名（"OpenCode Go" ↔ `opencode-go`）自动成立。

## 5. CLI 调用细节

- 命令前缀：`OPENCODE_BIN`（默认 `opencode`），`shlex.split`（Windows `posix=False`）。
- 超时：`LOOP_PROVIDER_LOGIN_TIMEOUT`（默认 10 秒）。
- 可执行解析：按调用方 `env` 的 `PATH` / `PATHEXT` 自行解析（Windows 环境键大小写不敏感）；
  含目录的显式路径直接判定、与 `PATH` 无关；显式后缀（`.exe/.com/.bat/.cmd/.ps1`）不再追加扩展名；
  `.cmd/.bat` → `[COMSPEC, "/d", "/c", exe, *args]`；`.ps1` → 解析到的 PowerShell
  （调用方 `PATH` → `SystemRoot` 推导，找不到即受控降级）`-NoProfile -NonInteractive -File`。
- 子进程：`Popen(..., stdout/stderr=PIPE, text=True, encoding="utf-8", errors="replace", env=env)`；
  POSIX 用 `start_new_session`。超时清理：Windows `taskkill /F /T`（带超时）→ `kill()`，
  POSIX `killpg`；随后有界回收管道（限时 `communicate` → daemon 线程收敛 → 限时 `wait`），
  公共 API 最坏耗时 = CLI 超时 + 有界宽限，绝无无界阻塞。
- 表格解析：逐行 `strip` → 跳过空行与表头 → `re.split(r"\s{2,}", line)` →
  ≥3 段时首段 = integration、末段 = source、中间 `" ".join` = label。
- **失败不崩溃**：CLI 缺失 / 超时 / 非零退出时，`provider_login_status` 返回
  `logged_in=False, error=<可操作说明>`；`list_integrations` 返回 `[]`。

## 6. 安全约束

- 只解析三列表格；不读 `auth.json`、数据库或环境变量里的 key。
- 错误信息永不含原始 stdout / stderr 全文；stderr 只经 `redact_secrets`（已有模块）
  脱敏并限长（≤ 200 字符）。
- 不打印、不记录、不返回任何凭据字段。

## 7. 测试矩阵（`tests/test_provider_login.py`）

| 用例 | 判据 |
|---|---|
| 表格解析（无表头、2+ 空格、含空格集成名） | 字段逐项一致 |
| 同一 provider 多行（stored + environment） | 选 stored；只有 environment 时选 environment |
| 未知 source | 列出但不算已登录 |
| 精确匹配 | `opencode` 不命中 "OpenCode Go"；`opencode-go` 命中 |
| fake CLI（跨平台，Python 脚本） | 通过 `OPENCODE_BIN` 注入 |
| Windows `.cmd` 垫片 | 仅 Windows：临时 `.cmd` 能被执行（skipif 其他平台） |
| CLI 缺失 | 不抛异常；`error` 非空、含指引 |
| 超时 | 同上（fake CLI sleep + 短超时 env） |
| 非零退出 + stderr 带假 secret | `error` 不含该 secret（脱敏生效） |
| `require_provider_login` | 未登录抛 `ProviderLoginError`，消息含 `opencode auth login` |
| 多后端扩展 | 自定义 backend 通过 `backends=` / `register_backend` 命中，`backend` 字段正确 |
| 不读凭据文件 | 全程不打开 `auth.json`（实现层面：只跑 CLI） |

## 8. 非目标

- 不实现登录流程本身（由 OpenCode 负责；调用方提示 `opencode auth login`）。
- 不读数据库 / `auth.json` / 环境变量里的 key。
- 不改任何 provider 的请求实现。

## 9. 接口文档同步

`03-interfaces` 的公开 API 清单在 T16（#6）统一回填，本迭代只保证模块 docstring 完整。
