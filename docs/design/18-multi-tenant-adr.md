# 18 多租户与用户隔离 ADR（#44 · 迭代 30）

> 适用版本：0.6 开发线（`0.6.0.dev0`）；版本状态见 [README](../README.md#版本状态)。

> 决策票（迭代 30）：给服务化（#43）与托管网关（#69，ADR 17）补最小多租户隔离原语。
> 本轮只交付本 ADR、两个 `store` 隔离原语与隔离测试，**不改现有存储入口的签名与默认布局**，
> 不新增运行时依赖，不引入认证 / 鉴权实现。

## 1. 背景

- ADR 17 的托管网关把上游凭据收在服务端，产品 token 由平台签发；后续按租户签发 token、
  按租户限流 / 计量（#44）需要一个**隔离的存储命名空间**。
- 现有 `store` 以 `<home>/<app_dir>/threads/<thread_id>/` 定位线程，`app_dir` 缺省为
  `DEFAULT_APP_DIR`（`.loop-graph-core`），下游可传自己的应用目录名。没有任何租户概念：
  两个用户用同一个 `thread_id` 会落到同一个目录，互相读写 state、抢同一把锁。
- 框架的定位是**库**而不是服务：不做登录、不做 token 校验、不知道谁是租户。
  它应当提供的是**隔离原语 + 格式校验**，并把身份判定留给应用层。

## 2. 决策：租户隔离 = 命名空间隔离

- **租户标识**：`tenant_id` 是单段安全名字，**只接受小写 ASCII**：`^[a-z0-9][a-z0-9._-]{0,63}$`。
  拒绝大写字母（Windows / 大小写不敏感 macOS 文件系统上 `Acme` 与 `acme` 会落到同一目录，
  导致租户别名串线）、`.` / `..`、路径分隔符、Windows 保留设备名、结尾点 / 空格、空值；
  非法抛 `TenantIdError`（`ValueError` + `StorageFailure`），错误信息注明须使用小写 ASCII。
  租户名规范化为小写即可跨平台保证 `tenant_id` 与目录一一对应。
- **租户作用域**：`tenant_app_dir(app_dir=DEFAULT_APP_DIR, tenant_id=None) -> str`
  - `tenant_id is None`：原样返回 `app_dir`（无租户，与旧行为完全一致）；
  - 否则返回 `f"{app_dir}/tenants/{tenant_id}"`，作为 `app_dir` 传给
    `threads_root` / `thread_dir` / `repo_lock_dir`，得到租户隔离的线程目录、lock 目录与产物目录。
- **不改存储 API**：`threads_root` / `thread_dir` / `repo_lock_dir` 等现有 `store` 入口的签名、
  参数语义与默认值都不变；租户只是 `app_dir` 的一个取值。现有下游代码零改动。
- **权限模型在应用层**：租户能做什么（读写哪些 thread、能否 approve / resume、配额多少）
  由应用层 / 网关决定。框架只保证：不同 `tenant_id` 算出的路径互不可达、互不嵌套。

## 3. 路径布局与隔离边界

```text
<home>/
  <app_dir>/                            # 无租户（旧行为，默认 .loop-graph-core）
    threads/<thread_id>/
    locks/repo-<sha256[:16]>/
  <app_dir>/tenants/
    <tenant-a>/
      threads/<thread_id>/              # 与 tenant-b 同 thread_id 互不冲突
      locks/repo-<sha256[:16]>/         # 仓库锁按租户隔离
    <tenant-b>/
      threads/<thread_id>/
      locks/repo-<sha256[:16]>/
```

| 资源 | 隔离方式 | 说明 |
|---|---|---|
| 线程目录 / state | 随 `app_dir` 不同而不同 | 同一 `thread_id` 在两个租户下是两个目录，读写互不可见 |
| 线程锁 `.lock` | 锁文件路径随线程目录 | `thread_lock` 基于路径（进程内 mutex + OS 锁），路径不同即锁不同 |
| 仓库锁 | `repo_lock_dir(..., app_dir=scoped)` 落在 `<scoped>/locks/` | 跨租户的 apply / revert 不再互相阻塞 |
| 产物 / 快照 / failure.json | 全在线程目录内 | `safe_path` 以线程目录为根，租户隔离后自动继承 |
| 默认（无租户）命名空间 | `tenant_id=None` 不动 | 旧布局与旧行为不变 |

边界声明：

- 租户目录是 `<app_dir>/tenants/<tenant_id>`，`tenant_id` 单段、只允许小写 ASCII 且不含
  `/`、`.`、`..`，因此两个合法租户的路径**互不相等、互不为前缀**（不存在一个租户是另一个
  租户的子目录；大小写写法的别名也被拒绝，不会在大小写不敏感文件系统上合并）。
- `thread_dir` 与 `repo_lock_dir` 共用 `_safe_app_dir_root`：先 resolve home（解析异常统一抛
  `ThreadIdError`），逐段拒绝符号链接（`tenants` 段与 `<tenant_id>` 段都在检查范围内），
  拒绝绝对路径 / 含 `\` / 空段 / `.` / `..` 型 `app_dir`，并兜底确认最终路径落在 resolved
  home 内且与候选路径一致。`thread_dir` 再检查 `threads` 与 `thread_id`，`repo_lock_dir`
  再检查 `locks` 与锁目录；预置链接时拒绝且绝不会在链接目标创建锁。
- 不同租户**不共享** threads、locks、artifacts、快照与诊断文件。
- 本轮**不做**：配额 / 计费、审计字段、per-tenant policy、租户目录的自动创建 / 迁移、
  认证 / token 签发（均在应用层或后续迭代）。

## 4. 信任模型

- `tenant_id` **必须**来自服务端鉴权后的可信上下文（例如网关校验产品 token 后得到的
  `(tenant_id, user_id)` 映射），**不得**直接取客户端请求参数、header 或文件名。
  否则客户端可以任意指定别的租户越权访问。
- 框架**只做格式校验与路径隔离**：`validate_tenant_id` 拒绝可能逃逸 / 歧义的名字，
  `tenant_app_dir` 保证命名空间不重叠。框架无法判断一个合法 `tenant_id` 是否属于当前调用者。
- 与 ADR 17 的衔接：产品 token → 租户映射由网关维护；网关把解析后的 `tenant_id` 传给
  `tenant_app_dir`，再把 scoped `app_dir` 交给 `store` / `session` / `repo_lock_dir`。
  token、上游凭据不进入 `tenant_id`、线程状态或观测字段。
- 无租户模式（`tenant_id=None`）的信任前提是**单用户本地使用**；多用户服务必须显式传 `tenant_id`。

## 5. 用法

```python
from loop_graph_core.store import TenantIdError, repo_lock_dir, tenant_app_dir, thread_dir

scoped = tenant_app_dir(tenant_id="acme")          # .loop-graph-core/tenants/acme
directory = thread_dir(home, "loop-20261225T000000Z-ab12", scoped)
locks = repo_lock_dir(home, repo, app_dir=scoped)

# 无租户（旧行为）：
assert tenant_app_dir(tenant_id=None) == ".loop-graph-core"
# 非法（路径逃逸 / 保留名 / 空值）：抛 TenantIdError
tenant_app_dir(tenant_id="../other")
```

## 6. 验收映射

| 验收项 | 位置 |
|---|---|
| `tenant_app_dir(None)` / 缺省行为不变 | `tests/test_tenant_isolation.py` |
| 非法 `tenant_id` 被拒绝（空、`..`、斜杠、保留名、超长、结尾点、大写字母） | `tests/test_tenant_isolation.py` |
| `app_dir` 符号链接 / 绝对路径 / `..` 在 `thread_dir` 与 `repo_lock_dir` 均被拒绝 | `tests/test_tenant_isolation.py` |
| 两租户的 `thread_dir` / `threads_root` / `repo_lock_dir` 不同且互不嵌套 | `tests/test_tenant_isolation.py` |
| 同一 `thread_id` 在两租户下 state 互不可见 | `tests/test_tenant_isolation.py` |
| 以 scoped `app_dir` 构造的存储对象跨租户读不到对方 state | `tests/test_tenant_isolation.py` |
| 仓库锁随租户不同（锁隔离） | `tests/test_tenant_isolation.py` |
| 异常层级登记 | `tests/test_errors.py` |
| 零新依赖、默认布局不变、现有测试全绿 | `ruff check .` / `pytest -q` |

## 7. 演进

| 阶段 | 能力 |
|---|---|
| P0（本轮） | `tenant_app_dir` 命名空间隔离 + `validate_tenant_id` 校验 + 隔离测试 |
| P1 | 配额 / 限流（按租户计数，超额 429）；per-tenant policy（模型、并发、状态上限） |
| P2 | 审计字段（谁 / 何时 / 哪个租户 / 什么操作，只存安全元数据）；租户存储迁移与清理 |

后续扩展点保持兼容：新能力在 `tenant_app_dir` 之上叠加（如 `tenants/<id>/quota.json`、
`tenants/<id>/audit/`），不改变 `threads/` 与 `locks/` 的既有相对布局。
