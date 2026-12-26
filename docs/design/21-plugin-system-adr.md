# 21 插件系统与热插拔 ADR（#72 / 迭代 35）

> 状态：已接受（方案阶段，已按Codex两轮对抗审查修订：`adr21-review.md` 6个P1 + 3个P2，`adr21-recheck.md` 1个P1 + 2个P2；本轮只落ADR，不写实现代码）。
> 适用版本：0.8开发线（`0.8.0.dev0`）。
> 关联：[ADR 20兼容升级契约](20-compatibility-contract.md)、[03-interfaces](03-interfaces.md)、
> [04-architecture](04-architecture.md)、`graph/dag.py`、`graph/spec.py`、`graph/engine.py`、`errors.py`、`observability.py`。

## 1. 结论

先把硬边界钉死。插件系统的v1只做一件事：让受信插件往里注册具名节点工厂，并且能在宿主进程内热插拔而不中断已有图。

| 项 | v1决策 |
|---|---|
| 兼容契约 | 遵守ADR 20：自v0.7.0起只增不删；插件API签名按§11冻结后，才在原型验收通过时纳入后续兼容基线 |
| 扩展点 | 唯一扩展点`node_factory`；插件工厂经`NodeRegistry.snapshot()`+适配层构图快照组合，注入未改签名的`build_graph` |
| 插件形态 | 单入口文件`plugin.py`（目录插件只可多一个可选`plugin.toml`，v1不支持目录内辅助模块导入） |
| 哈希来源 | 只由allowlist记录；manifest不允许`sha256`字段；哈希覆盖`plugin.py`+可选`plugin.toml`原始字节 |
| 发现与开关 | `LOOP_PLUGIN_PATHS`、`<home>/<app_dir>/plugins/`、CLI`--path`；默认禁用未知插件，allowlist显式`enabled`才加载 |
| 校验分层 | `inspect`/发现/列表/状态只读静态metadata不执行代码；`validate`/`enable`是显式授权的动态执行（跑插件顶层代码） |
| 信任模型 | 受信进程内加载，无沙箱；生产需人工审阅/签名/容器隔离，不宣称沙箱安全 |
| 控制面 | 唯一生效路径是宿主进程内`PluginManager` API；CLI`enable/disable/reload`只改磁盘allowlist，宿主`sync_from_disk()`或`manager.watch()`后生效 |
| 热插拔 | 不可变代际+单指针替换+`state_version`并发仲裁；已编译图持有旧代际callable，新构图用新快照；旧在途reload失效返回`SUPERSEDED` |
| CLI | `python -m loop_graph_core.plugins <cmd>`，`--json`单对象、0/1退出码、9个稳定`error.code`带优先级 |
| watch | CLI`plugin watch`只是磁盘观察（不执行插件代码）；宿主`manager.watch()`是同步控制（会执行插件代码） |
| 观测 | 新增`PluginError(LoopGraphError)`层级；生命周期走`safe_count`/`safe_observe`/`span` |

说白了，v1的野心就这么多。不做插件市场，不做沙箱平台，也不把LLM/tool/CLI子命令这些口子一次全开。另一个要说清的：独立CLI进程改不了另一个运行中宿主内存里的代际指针，别把磁盘改配置吹成跨进程即时热切换。

## 2. 兼容契约（ADR 20）

- 本ADR §11冻结的插件API（`Plugin`、`plugin_node`、`PluginGeneration`、`PluginInfo`、`PluginStatus`、`SyncResult`、`WatchEvent`、`PluginManager`、`NodeRegistry.snapshot`、`PluginError`及错误码）在原型签名冻结并通过验收后，记录为后续兼容基线；落地后即v1稳定面：后续只增可选字段与扩展点，不删、不改名、不改默认行为。
- 插件API签名冻结之前不得对外宣称稳定；冻结后若需改签名，按v0.8开发线的未稳定新增API处理，原型验收前一次改完。
- 现有核心行为只做兼容增量：
  - 新增`NodeRegistry.snapshot()`与适配层组合快照；`NodeRegistry.register/resolve`的重复注册报错、未知类型报错语义不变；`build_graph`、`compile_graph`签名不变。
  - `GraphSpec.__post_init__`把`nodes`复制为只读映射；传入dict的调用方行为不变，`GraphSpec`字段签名不变。
  - `CompiledGraph`在编译时固定节点callable集合；`invoke`契约不变。
- 插件manifest新增字段必须可选；旧manifest不带新字段继续可读。未知字段在validate阶段给出告警而不是报错，**例外**：`sha256`字段禁止出现，出现即按`VALIDATION`拒绝（防止manifest哈希自引用）。
- 插件加载/热更新不触碰核心持久化格式：state/artifacts/allowlist之外的落盘对象语义不变（ADR 19/20）。插件版本切换不得破坏已持久化的state与工件。
- 核心现有入口不变：`loop_graph_core.cli`的契约（单JSON、0/1退出码、UTF-8）不动，插件CLI另起模块入口，并按§7定义自己的JSON/文本错误行为。
- 新异常必须继承`LoopGraphError`，调用方`except LoopGraphError`继续兜住全部框架异常。

## 3. 扩展点边界

### 3.1 v1扩展点

| 扩展点 | v1状态 | 注入位置 | 约束 |
|---|---|---|---|
| `node_factory` | 实现 | `NodeRegistry.snapshot()`+适配层组合快照，传入未改签名的DAG`build_graph` | 插件提供具名节点工厂，工厂产出`NodeFn`；类型名重复（装饰器与`nodes=`、插件间、与静态registry冲突）一律报错，不静默覆盖 |

- 构图组合顺序：静态`NodeRegistry`快照 + 插件活动代际快照，组合成不可变`NodeRegistrySnapshot`（实现`resolve`/`types`，与`NodeRegistry`同接口）。同名类型冲突抛`PluginValidationError`（`VALIDATION`），不按先后覆盖。
- 插件节点输入输出受`NodeFn`签名约束：读`Mapping` state，返回部分更新或`None`。框架不向插件节点传store/session/gate内部句柄。
- 节点不绕过线程锁与`safe_path`是**受信插件作者约定**，不是框架强制能力（见§3.3）。别把约定写成保证。

### 3.2 显式延后（不在v1实现）

下列扩展点列作后续设计，v1的API不预留占位参数，避免先锁死错误形状：

- LLM transport/provider注入；
- tool循环adapter注入；
- 产物探针（probe）；
- CLI子命令扩展；
- 门禁规则与可观测钩子插件化。

### 3.3 框架强制边界与受信作者约定

| 项 | 性质 | v1口径 |
|---|---|---|
| `safe_path`/线程锁 | 框架强制面，仅约束核心存储入口 | 核心`store`/`session`/`artifacts`入口继续校验路径与锁序 |
| 插件访问文件/网络/os | 无强制限制 | 进程内插件可自行`import os`/`import loop_graph_core.store`并直接访问文件系统；框架不给句柄不等于阻止访问 |
| 插件不绕过锁与`safe_path` | 受信作者约定 | 插件作者应复用核心入口；违反约定框架无法检测或阻断 |
| `inspect`的permissions | 插件声明元数据 | 仅回显插件自己声明的权限清单，不是框架发现或强制实施的权限 |
| core state语义/落盘格式/错误层级第一基类 | 受信作者约定+核心兼容门禁 | 插件不得改核心模块；core API不变由ADR 20门禁守卫，但同进程恶意代码可改内存，靠审阅兜底 |

## 4. 插件形态

### 4.1 最小声明

单入口文件`plugin.py`即可，十行内写完：

```python
from loop_graph_core.plugins import Plugin, plugin_node

@plugin_node("echo")
def build_echo(node):
    def run(state):
        return {"echo": state.get("text", "")}
    return run

PLUGIN = Plugin(name="echo-plugin", version="0.1.0", api_version="1")
```

- `@plugin_node("echo")`把工厂登记到当前模块的待收集列表，返回原函数；`PLUGIN = Plugin(...)`收集这些登记。也可以不用装饰器，直接写`Plugin(..., nodes={"echo": build_echo})`。
- 两种写法同时登记同名节点时抛`PluginValidationError`（`VALIDATION`），不是后写覆盖；同一装饰器重复名字同样报错。
- 模块内必须恰有一个模块级`PLUGIN`且是`Plugin`实例；缺失或类型不对即`VALIDATION`。
- 目录形态：只允许`plugin.py`（必需）与`plugin.toml`（可选）两个参与加载与哈希的文件。v1**不支持目录内辅助模块导入**：加载时不把插件目录加入`sys.path`，插件必须自包含在`plugin.py`里；目录内其他文件不哈希、不加载、不承诺存在。
- 模块顶层会执行。`validate`/`enable`/宿主加载都从pinned bytes编译执行顶层代码，副作用由调用者与插件作者自负（见§5.2）。

### 4.2 manifest（可选）

`plugin.toml`允许字段：

| 字段 | 必填 | 说明 |
|---|---|---|
| `name` | 否 | 与`PLUGIN.name`一致；不一致即`VALIDATION` |
| `version` | 否 | 与`PLUGIN.version`一致；不一致即`VALIDATION` |
| `api_version` | 否 | 如有，静态必须为`"1"`；与`PLUGIN.api_version`不一致即`VALIDATION` |
| `entry` | 否 | v1只允许省略或精确等于`"plugin.py"`；其他值（含绝对路径、反斜杠、`..`）按§5.3校验并拒绝，拒绝码`PATH_ESCAPE` |
| `extension_points` | 否 | 缺省`["node_factory"]`；出现未支持的扩展点即`VALIDATION` |
| `permissions` | 否 | 可选字符串列表；声明权限元数据（仅回显，不实施权限模型）；与`PLUGIN.permissions`同时声明时须一致 |

- 其他未知键给告警（additive兼容）；**`sha256`不是允许字段**，出现在`plugin.toml`即按`VALIDATION`拒绝。manifest不参与自身哈希，权威哈希只由allowlist记录（§5.2、§5.3）。
- 没有manifest时，框架以`PLUGIN`对象补齐等价元数据。动态validate检查：声明对象存在、`name`/`version`非空字符串、`api_version`精确为`"1"`、节点名非空且不重复、每个节点工厂可调用、装饰器与`nodes=`无冲突。静态validate只做AST/manifest解析，不执行代码，不保证`PLUGIN`运行期取值与工厂可调用性。

## 5. 发现、allowlist与信任边界

### 5.1 发现路径

| 来源 | 语义 | 说明 |
|---|---|---|
| `LOOP_PLUGIN_PATHS` | 环境变量，`os.pathsep`分隔的目录列表 | 只用于发现候选插件，不等于启用，不触发导入 |
| `<home>/<app_dir>/plugins/` | 默认插件根 | 每个子目录或单文件一个候选，只读元数据 |
| CLI`--path` | 单次命令指定路径（文件或目录） | 覆盖发现目标，不修改全局配置 |

- 同名插件在多个来源同时出现即报错（歧义不猜），错误码`VALIDATION`，`details.candidates`列出冲突路径。`NOT_FOUND`只表示名字或路径不存在。
- 常规发现/`list`/`status`只读磁盘allowlist与静态manifest/AST元数据，绝不导入allowlist外插件。

### 5.2 默认禁用、静态/动态校验分层

- **默认禁用**：allowlist文件`<home>/<app_dir>/plugins.json`记录`name`、`path`、`sha256`、`version`、`enabled`、`updated_at`。只有`enabled=true`且`path`+内容哈希匹配的插件才在宿主加载。发现到但未登记者一律`DISABLED`。allowlist外插件不执行任何import（发现与列表阶段只读元数据）。**allowlist的`sha256`是唯一权威哈希**，manifest不提供哈希字段。
- **校验分层**：

| 命令/路径 | 是否执行插件代码 | 行为 | 输出标记 |
|---|---|---|---|
| 宿主常规发现/`list`/`status` | 否 | 只读allowlist与静态metadata | `dynamic_validated: false`（仅静态） |
| `inspect <path>` | 否 | 静态AST/manifest解析，回显声明能力/节点/permissions元数据 | `dynamic_validated: false` |
| `validate <path>` | **是**（显式用户授权） | 静态检查后从pinned bytes编译执行顶层代码，核验`PLUGIN`/工厂可调用/节点冲突；不写allowlist | `dynamic_validated: true` |
| `enable <name>` | **是**（显式用户授权） | 按§5.3顺序：读字节一次→静态检查→固定哈希→从同一pinned bytes编译执行→写allowlist | `dynamic_validated: true` |
| 宿主加载/`reload` | 是（仅allowlist `enabled`插件） | 校验pinned哈希后从同一份读取字节编译执行 | — |

- 讲清楚：`validate`与`enable`都会跑插件顶层代码，都可能产生副作用；它们是用户显式授权的动作，不是默认启用流程。宿主运行期默认禁用策略只约束宿主加载入口与自动发现。
- `enable`时，若计算哈希与allowlist已有记录不一致，必须显式`--refresh`重新人工确认后更新pinned哈希；`--refresh`不跳过静态/动态校验。
- 加载/热更新时重算内容哈希，与allowlist记录不一致即`INTEGRITY`拒绝，不自动更新记录。
- 漂移后`enable <name> --path <path> --refresh`重新固化哈希并写allowlist。

### 5.3 entry路径规范化、哈希与读取竞态边界

- v1只有单入口`plugin.py`；目录插件可选`plugin.toml`。不读取、不哈希、不导入目录内其他文件。
- 路径规则（插件根内相对路径）：拒绝绝对路径、反斜杠`\`、`..`段、`.`段之外的非规范段、空段、NUL、Windows盘符（`C:`等）、UNC（`\\server\share`）、任何符号链接组件（插件根自身及`plugin.py`/`plugin.toml`逐段的`lstat`/`is_symlink`检查）；最终`realpath`必须仍在解析后的插件根内。违反即`PATH_ESCAPE`。
- 插件根解析：`Path(plugin_root).resolve(strict=True)`，根必须是目录；单文件形态的根是其所在目录，入口固定`plugin.py`。
- 内容哈希v1定义（allowlist权威值）：收集`plugin.py`与存在的`plugin.toml`**原始字节**，按UTF-8相对路径字典序排序，逐个编码`u32be(len(path_utf8)) || path_utf8 || u64be(len(content)) || content`，拼接后取SHA-256十六进制小写。目录插件没有辅助模块，所以哈希覆盖全部参与执行的字节。manifest不含`sha256`字段，不存在哈希自引用；若出现该字段按`VALIDATION`拒绝。
- **pinned-bytes承诺（可兑现部分）**：读取一次字节→对这份bytes做静态AST检查→计算哈希→用`compile(bytes, "<plugin>:<relpath>", "exec")`在独立命名空间执行；执行期间不再按路径重读。因此执行内容始终等于已校验字节：读完后替换文件或换链，不会导致执行另一份代码。
- **路径检查与打开竞态（明确边界）**：读取前后各做一次`lstat`/`realpath`与逐组件检查（含入口与manifest）；任一次发现漂移即`INTEGRITY`失败关闭，不执行、不写allowlist。但Windows标准库没有`openat`/目录fd逐级打开的等效能力，路径检查与实际打开之间仍存在纯路径竞态窗口；v1**不宣称消除该窗口**，威胁模型假设插件根不被不可信方并发改写。即便发生竞态，前后检查的失败关闭与pinned bytes保证后果只能是"失败"或"执行已校验字节"，不会执行另一份内容；不承诺纯路径窗口下绝不读取根外文件。

### 5.4 信任边界

| 边界 | v1口径 |
|---|---|
| 执行模型 | 受信插件在宿主进程内加载，与宿主同权限、同地址空间 |
| 沙箱 | 无。不限制插件读写文件/网络/环境变量；不要把不可信插件放进生产 |
| 生产建议 | 人工审阅源码、allowlist哈希锁定、容器/虚拟机隔离、只读挂载凭据 |
| 凭据 | 框架不向插件分发凭据；插件日志遵循`redact_secrets`；`PluginError`消息与诊断不打印凭据 |
| 权限声明 | `inspect`输出的permissions只是插件声明元数据，框架不实施权限模型 |

讲清楚：v1不是安全隔离机制，是受信扩展与开关治理机制。别拿它当沙箱宣传，也别拿"不绕过锁"当框架保证。

## 6. 热插拔状态机

### 6.1 状态与迁移

状态链：`disabled -> loaded -> enabled -> reloading -> enabled | rolled_back -> disabled`。

| 状态 | 含义 | 允许迁移 |
|---|---|---|
| `disabled` | 未登记或显式停用；新查找被拒绝 | `loaded`（静态+动态validate通过） |
| `loaded` | 模块已从pinned bytes编译执行且验证通过，尚未启用 | `enabled`、`disabled` |
| `enabled` | 当前代际可被`node_factory`快照采用 | `reloading`、`disabled` |
| `reloading` | 正在锁外加载并校验新代际；旧代际继续服务 | `enabled`（切换成功）、`rolled_back`（失败回滚）、`disabled`（被disable抢占） |
| `rolled_back` | reload失败，活动指针保持上一代际；无上一代际时等价`disabled` | `reloading`（重试）、`disabled` |

- `disable`在`enabled`/`rolled_back`/`reloading`均可提交为`disabled`；一旦提交，新查找立即抛`PluginDisabledError`（`DISABLED`）。
- `rolled_back`不是错误退出：它是可观测状态标签，status同时给出失败原因与当前活动代际。
- 未登记/未启用的插件冷加载（`load`）直接拒绝并提示先`enable`。

### 6.2 代际快照与模块隔离

```python
@dataclass(frozen=True)
class PluginGeneration:
    version: str
    sha256: str
    module: ModuleType
    factories: Mapping[str, NodeFactory]  # MappingProxyType只读视图
    loaded_at: str
```

- manager持`threading.RLock`，保护状态字段、`state_version`、代际指针与allowlist写入；切换是单个代际指针替换，不是就地改映射。
- 每次加载/reload生成新的不可变`PluginGeneration`；每次用唯一模块名`loop_graph_plugin_<sanitized_name>_<gen>`与全新模块字典，从pinned bytes`compile`+`exec`；禁止`importlib.reload`，禁止复用旧模块对象或globals。`<gen>`为进程内单调递增整数，`loaded_at`为UTC ISO-8601。
- 旧代际对象不原地修改；旧代际的globals只被旧callable引用。已编译图通过callable引用继续观察旧代际globals，新代际改模块级变量不影响旧图。
- v1不提供强制unload，也不做图引用追踪或代际lease：manager在切换后只丢弃自己持有的旧代际引用，由Python引用计数/GC在无callable引用时回收。文档不承诺"确认无图引用后unload"，也不强行中断线程。
- 锁内不做import、不做validate/哈希计算、不执行插件节点；重活放锁外，提交时进锁做版本检查与指针切换。

### 6.3 构图原子快照（核心不变量）

1. **一次构图只用一个代际快照**：宿主构图入口先调用`manager.compose_registry(static_registry)`；适配层在manager锁内一次性取当前活动代际（含factories副本）与静态`NodeRegistry.snapshot()`，在锁外组合成不可变`NodeRegistrySnapshot`，再传给未改签名的`build_graph`。`build_graph`对该快照解析所有节点；构图期间发生的reload/disable只影响下一次快照，不会混用代际，也不会让本张图中途失败。
2. **`NodeRegistry.snapshot()`**：返回不可变快照（types→factory副本，接口含`resolve`/`types`）。现有`NodeRegistry.register/resolve`行为不变，重复注册照旧抛`DagError`。
3. **`GraphSpec`真正冻结**：`__post_init__`把`nodes`复制成`MappingProxyType(dict(nodes))`，外部后续改原dict不影响已构造的`GraphSpec`。
4. **`CompiledGraph`固定callable集合**：`compile_graph`在两引擎路径中都把当前`spec.nodes`复制成私有映射并让执行闭包只读该副本；编译后改源`GraphSpec`/manager不改变已编译图的函数集合。
5. **代际存活靠引用**：`GraphSpec`/`CompiledGraph`持有的callable正常引用旧代际globals；manager不追踪引用，也不强杀执行。

### 6.4 状态版本与并发仲裁

- manager持单调递增`state_version`；任何提交型生命周操作（`enable`/`disable`/`reload`提交/`sync_from_disk`应用变更）在锁内提交时自增。
- 每个操作启动时捕获`start_version`。`reload`在锁外加载校验完成后，进锁比较当前`state_version`：
  - 仍等于`start_version`：提交新代际并自增版本，回到`enabled`；
  - 已变化（期间发生`disable`、`enable`或其他reload提交）：丢弃新代际，返回`SUPERSEDED`错误，不改变状态。绝不把已停用插件重新置为`enabled`。
- **优先级：最后提交者胜**。`disable`是短锁操作，先提交即自增版本，任何更早开始的在途reload提交时都会`SUPERSEDED`失效。
- 同一插件同一时刻只允许一个在途reload（单飞）；并发reload请求要么等待要么因版本变化得到`SUPERSEDED`，不排队重放旧请求。
- **跨进程allowlist锁**：`PluginManager.allowlist_lock()`基于`store.thread_lock`锁定`<home>/<app_dir>/plugins/.lock`，所有allowlist读-改-写与最终检查+内存提交在该锁内完成，独立CLI阻塞等待同一路径；锁序恒为`_plugin_lock -> allowlist_lock -> self._lock`，不在持`store.thread_lock`时调用插件控制面。
- 插件节点执行在manager锁外；节点的长操作不阻塞指针切换，也不因reload/disable被中断。

### 6.5 不变量汇总

| # | 不变量 |
|---|---|
| 1 | 构图开始取一次快照，整张图只解析同一代际；reload/disable只影响下一次快照 |
| 2 | 新图用快照时的当前代际：`enabled`用新代际，`rolled_back`保留旧代际，`disabled`抛`PluginDisabledError` |
| 3 | 先加载校验（pinned bytes、哈希、`api_version`、工厂可调用）后切换；失败保留旧代际并进`rolled_back` |
| 4 | `disable`不碰在途线程与已编译图；`compiled.invoke`执行期间不重读manager |
| 5 | 旧reload提交时版本不匹配则丢弃并返回`SUPERSEDED`，不得复活已停用插件 |
| 6 | 每次加载用唯一模块名与独立命名空间，不原地reload；旧图持有旧globals |
| 7 | 无强制unload、无引用追踪；旧代际交Python GC回收，不强行中断线程 |

### 6.6 与现有并发/锁的关系

- 插件manager锁与`store`线程锁、gate锁完全独立；锁序上不允许在持`thread_lock`时调用插件`reload`/`sync_from_disk`/`enable`。
- 锁内只做指针替换、版本比较、allowlist短写；动态导入、AST、哈希、插件节点执行都在锁外。
- 插件加载失败、声明非法、哈希漂移、路径逃逸都归为明确错误，不允许留下半初始化状态。

## 7. 控制面与CLI契约（AI调用友好）

### 7.1 控制面模型

- **唯一生效路径**：宿主进程内`PluginManager` API（`enable`/`disable`/`reload`/`sync_from_disk`/`watch`/`compose_registry`）。热插拔的代际切换只发生在这个进程内。
- **CLI是磁盘控制面**：独立启动的`python -m loop_graph_core.plugins enable/disable/reload`只修改磁盘allowlist与pinned hash，不连接其他宿主进程，不替换任何运行中宿主的内存代际。其效果是"宿主下次同步生效"：宿主调用`manager.sync_from_disk()`后把磁盘变化应用到内存（disable提交版本、enable/reload按pinned字节加载切换）。
- 宿主可选运行有界轮询`manager.watch(interval, duration)`周期调用`sync_from_disk()`，**会执行插件代码**（加载/切换新代际）；多个宿主进程各自poll各自的manager，互不共享内存状态；磁盘allowlist以最后写入为准，各宿主在下一次同步时收敛。单CLI进程无法直接替换另一个运行中宿主的内存代际，本ADR不承诺这种能力。
- 跨进程allowlist锁：CLI与宿主`PluginManager`共用`<home>/<app_dir>/plugins/.lock`（`allowlist_lock()`）串行化allowlist读-改-写与最终检查+内存提交，阻塞等待同一锁路径，消除最终检查后被另一进程改写allowlist的窗口。
- CLI`plugin watch`是**磁盘观察**，只轮询磁盘allowlist/元数据变化，绝不执行插件代码；与宿主`manager.watch()`不是同一个东西（§7.4）。

### 7.2 命令表

入口：`python -m loop_graph_core.plugins <cmd>`。模块级CLI，不改`loop_graph_core.cli`现状，不改其0/1退出码契约。

| 命令 | 参数 | 行为 | 是否执行插件代码 |
|---|---|---|---|
| `init <name>` | `--path` | 生成最小插件骨架与中文注释（`plugin.py`+可选`plugin.toml`） | 否 |
| `validate <path>` | | 静态检查后从pinned bytes动态执行并校验声明/`api_version`/扩展点/节点冲突；不写allowlist | 是 |
| `inspect <path>` | | 静态AST/manifest解析，输出能力、节点、manifest元数据、依赖与permissions声明（`dynamic_validated: false`） | 否 |
| `list` | | 列出发现与allowlist状态（含`enabled`/`sha256`/漂移标记/静态metadata） | 否 |
| `enable <name>` | `--path`、可选`--refresh` | 按§5.3顺序校验并写allowlist（`path`+pinned`sha256`+`enabled=true`）；宿主下次`sync_from_disk()`生效 | 是 |
| `disable <name>` | | 置`enabled=false`；宿主下次`sync_from_disk()`提交停用；已有编译图不受影响 | 否 |
| `reload <name>` | 可选`--path`、`--refresh` | 对入口做同样pinned动态校验后更新allowlist的`sha256`/`version`（供宿主同步识别变化）；不直接切换运行中宿主 | 是 |
| `status <name>` | | 只读静态/磁盘状态：allowlist条目、pinned哈希、静态metadata；不读取其他宿主内存状态 | 否 |
| `test <name>` | 可选`--node`、`--state '{...}'` | 在临时隔离home下走`PluginManager`同进程流程（含allowlist模拟、构图、双引擎invoke）输出结构化结果 | 是 |
| `watch` | `--interval`、`--duration` | 磁盘观察：有界轮询磁盘allowlist/元数据变化并输出NDJSON事件（`unchanged/disk_changed/disk_error/done`，见§7.4） | 否 |

### 7.3 JSON、文本与退出码

- 默认人类可读文本；传`--json`时，所有单次命令的成功结果与错误（含argparse用法错误）都在stdout输出**恰好一个**JSON对象，stderr为空。唯一例外是`watch`：它是事件流，无论是否传`--json`都逐行输出NDJSON（每行一个JSON对象）；参数越界在启动前按上述单命令规则处理。
- 不带`--json`时，成功写stdout文本；错误写stderr，stdout为空（与核心CLI习惯一致）。
- 进程退出码始终只有0/1（成功0，任何错误含用法错误1，不是argparse缺省的2）。`--json`模式不改变退出码。
- `--json`错误对象固定形状：

```json
{
  "ok": false,
  "command": "reload",
  "plugin": "echo-plugin",
  "error": {
    "code": "API_VERSION",
    "message": "api_version必须为字符串\"1\"；reload失败，已回滚到上一代际",
    "details": {"state": "rolled_back", "active_sha256": "..."}
  }
}
```

- **错误码判定**：先列出所有适用错误，按根因优先取优先级最高者作为唯一`error.code`，其余放入`details.additional`。
- **根因优先于操作级**：`API_VERSION`/`INTEGRITY`/`PATH_ESCAPE`/`VALIDATION`是根因码，均高于操作级`RELOAD_FAILED`；`RELOAD_FAILED`只用于无法归因到上述根因的宿主同步/加载失败（例如插件执行期抛出的未分类异常）。坏`api_version`导致reload回滚时返回`API_VERSION`，不是`RELOAD_FAILED`。
- **错误码与优先级**（高→低）：

| 优先级 | `error.code` | 触发场景 | 对应异常 | AI可采取的动作 |
|---:|---|---|---|---|
| 1 | `USAGE` | 参数缺失/未知子命令/参数组合非法/数值越界（含argparse用法错误） | `PluginError`（CLI层包装） | 按usage修正命令与参数 |
| 2 | `PATH_ESCAPE` | entry/路径含绝对路径、反斜杠、`..`、盘符、UNC、符号链接组件或逃出插件根；`entry`非`plugin.py` | `PluginPathError` | 修正为插件根内`plugin.py` |
| 3 | `INTEGRITY` | allowlist哈希与实际内容不一致、漂移；读取前后路径检查发现变化 | `PluginIntegrityError` | 人工复核后`enable --refresh` |
| 4 | `API_VERSION` | `api_version`缺失、空串、非精确`"1"`或宿主不支持 | `PluginApiVersionError` | 改`api_version="1"`或升级宿主 |
| 5 | `VALIDATION` | 声明缺失/非`Plugin`实例、manifest字段非法（含`sha256`）、语法/声明类编译错误、节点名重复、装饰器与`nodes=`冲突、节点冲突、扩展点不支持、同名候选歧义 | `PluginValidationError` | 改`plugin.py`/`plugin.toml`或消除歧义 |
| 6 | `NOT_FOUND` | 插件名或路径不存在 | `PluginNotFoundError` | 检查名称或`--path` |
| 7 | `DISABLED` | 未在allowlist显式启用，或已disable | `PluginDisabledError` | 先`enable`再加载 |
| 8 | `RELOAD_FAILED` | 宿主同步/reload失败且无法归因到上述根因，已回滚 | `PluginReloadError` | 看`details.state`与原因；修复后重试或`disable` |
| 9 | `SUPERSEDED` | 在途reload提交时发现`state_version`已变（被disable或更新操作抢占），新代际被丢弃 | `PluginSupersededError` | 重新读取`status`后决定是否重试 |

### 7.4 `watch`协议（两种watch，别混）

| 项 | CLI`python -m loop_graph_core.plugins watch` | 宿主`manager.watch(interval, duration)` |
|---|---|---|
| 性质 | 磁盘观察 | 同步控制（轮询并调用`sync_from_disk()`） |
| 执行插件代码 | 否，只读磁盘allowlist与静态元数据 | 是，可能加载/切换新代际执行顶层代码 |
| 事件`event`枚举 | `unchanged`、`disk_changed`、`disk_error`、`done` | `loaded`、`enabled`、`disabled`、`reloaded`、`sync_error`、`done` |
| 输出 | 事件流始终为NDJSON到stdout（不受`--json`影响） | 迭代`WatchEvent`；调用方负责序列化，字段同名 |

- 参数（CLI）：`--interval`秒，浮点，范围`0.1..60`，默认`1.0`；`--duration`秒，浮点，范围`0.1..3600`，默认`10.0`。越界或非数值在启动前按§7.3输出`USAGE`错误（`--json`单对象，退出1），不进入事件流。`manager.watch`默认值相同、同样执行范围校验（越界抛`PluginError`，`code="USAGE"`）。
- 事件公共字段（**每个事件含`done`都带**）：`event`、`ts`（UTC ISO-8601）、`seq`（从1递增）、`source`（`"cli"`或`"manager"`）。其余字段按事件填充，空值省略。
- CLI事件：

| `event` | 含义 | 额外字段 |
|---|---|---|
| `unchanged` | 本轮轮询磁盘allowlist无变化（心跳，按interval输出） | 无 |
| `disk_changed` | 磁盘allowlist/metadata有变化 | `changed`（`tuple[str, ...]`） |
| `disk_error` | 致命磁盘错误（allowlist不可读/不可解析→`VALIDATION`；校验漂移→`INTEGRITY`），始终终止watch | `code`、`message` |
| `done` | 结束 | `ok`、`reason`（失败时）、`count`（事件计数）、`duration` |

- 宿主`manager.watch()`事件：

| `event` | 含义 | 额外字段 |
|---|---|---|
| `loaded` | 新代际加载完成 | `plugin`、`state`、`sha256`、`state_version` |
| `enabled` | 插件应用为启用 | `plugin`、`state`、`sha256`、`state_version` |
| `disabled` | 插件应用为停用 | `plugin`、`state`、`state_version` |
| `reloaded` | 新代际切换成功 | `plugin`、`state`、`sha256`、`state_version` |
| `sync_error` | 单插件同步失败不终止；致命磁盘错误与CLI同范围：allowlist不可读/不可解析→`VALIDATION`，校验漂移→`INTEGRITY`，均终止 | `plugin`（可省）、`code`、`message`、`state` |
| `done` | 结束（duration到或致命错误） | `ok`、`reason`（失败时）、`count`、`duration` |

- CLI示例（含`done`）：

```json
{"event":"disk_changed","ts":"2026-12-26T00:00:01Z","seq":1,"source":"cli","changed":["echo-plugin"]}
{"event":"done","ts":"2026-12-26T00:00:10Z","seq":2,"source":"cli","ok":true,"count":1,"duration":10.0}
```

- 失败与退出：CLI参数越界按`USAGE`单对象退出；运行期allowlist不可读/不可解析输出`disk_error(code="VALIDATION")`后输出`done(ok:false)`并退出1；校验漂移输出`disk_error(code="INTEGRITY")`后输出`done(ok:false)`并退出1；正常到达 duration 输出`done(ok:true)`退出0。`manager.watch()`无进程退出码；单插件`sync_error`继续poll，致命磁盘错误发`sync_error(code="VALIDATION"|"INTEGRITY")`+`done(ok:false, reason=code)`后结束迭代。

## 8. 错误与观测

### 8.1 异常层级

- 新增`PluginError(LoopGraphError)`为插件子系统根异常，字段`code: str`、`details: Mapping[str, Any]`，构造`PluginError(code, message, *, details=None)`；`code`取值同§7.3错误码表。
- 子类追加分类标记作为额外基类（沿用`errors.py`的双继承mixin惯例）：`PluginValidationError(PluginError, ConfigFailure)`、`PluginPathError(PluginError, ConfigFailure)`、`PluginNotFoundError(PluginError, ConfigFailure)`、`PluginDisabledError(PluginError, ConfigFailure)`、`PluginIntegrityError(PluginError, ConfigFailure)`、`PluginReloadError(PluginError, ExecutionFailure)`、`PluginApiVersionError(PluginError, ConfigFailure)`、`PluginSupersededError(PluginError, ConfigFailure)`。各子类默认`code`固定并在未传时自动填入。
- 不修改任何已有异常的第一基类，`except LoopGraphError`仍兜住全部框架异常。

### 8.2 观测

| 事件 | 观测方式 | 关键字段 |
|---|---|---|
| 加载/启用/停用/热更新成功 | `safe_count("plugin.lifecycle", 1, event=..., result="ok")` | 插件名、代际`sha256`前16位 |
| 失败/被抢占 | `safe_count("plugin.lifecycle", 1, event=..., result="error")`+`safe_log("warning", ...)` | `error.code`、阶段、是否回滚 |
| 耗时 | `safe_observe("plugin.load_seconds", elapsed, stage=...)` | 阶段（validate/import/switch） |
| 状态追踪 | `span("plugin.<op>", plugin=..., state=...)` | 状态迁移前后、`state_version` |
| 同步 | `safe_count("plugin.sync", 1, applied=..., result=...)` | 应用数量、跳过数 |
| 失败原因 | `safe_log`字段 | `message`（已脱敏），不打印凭据 |

- 所有观测调用做失败保护（插件manager不得因可观测后端异常而中断生命周期操作）。
- 日志不打印凭据、不打印环境变量、不打印文件全文；哈希可打印前16位用于对账。

## 9. 兼容矩阵

| 插件`api_version` | 当前0.8.x（支持`1`） | 未来1.x（支持`1`） | 说明 |
|---|---|---|---|
| `"1"` | 允许加载 | 允许加载 | v1稳定面，只增可选字段与扩展点 |
| 缺失/空串 | `API_VERSION` | 拒绝 | 必须显式声明；唯一错误码，不再分叉到`VALIDATION` |
| `"1.0"`/`1`（非精确字符串） | `API_VERSION` | 拒绝 | 精确匹配字符串`"1"` |
| `"2"`或更高 | `API_VERSION` | 视宿主是否支持 | 不猜测、不降级执行 |
| 未知manifest字段 | 告警 | 增量支持 | 只增不删 |
| manifest含`sha256` | `VALIDATION` | 同样拒绝 | manifest不允许自引用哈希，权威哈希只在allowlist |
| 未知扩展点 | `VALIDATION` | 视支持情况 | 未声明的扩展点不启用 |
| 同名插件多候选 | `VALIDATION` | 同左 | 歧义不猜 |
| 目录内辅助模块 | 不支持：静态检查发现本地模块import报`VALIDATION`；运行期不把插件目录加入`sys.path` | 后续设计 | 自包含单文件 |

热更新与持久化兼容：插件代际切换不改变state/artifacts/schema_version信封的读写语义；旧插件产出的state形状被新代际读取时仍走既有业务校验规则。

已编译图兼容：`GraphSpec`/`CompiledGraph`编译时固定callable集合；reload/disable/`rolled_back`均不改变已编译图的节点函数引用。

## 10. 验收

### 10.1 文档与契约

- [ ] 本ADR经Codex对抗审查并完成修订（状态机、信任边界、控制面、路径与哈希、构图快照、并发仲裁、CLI错误码与watch协议齐全）。
- [ ] `docs/README.md`索引登记21号ADR；`docs/MIGRATION.md`登记M32（新增能力，无破坏性变更）。
- [ ] CLI错误码表9项与`PluginError.code`一一对应，按根因优先级做表驱动输入→输出测试。

### 10.2 安全与校验时点测试

- [ ] 顶层带副作用探针的插件：`inspect`/`list`/`status`不执行探针；`validate`、`enable`执行探针；宿主启动与常规发现不导入allowlist外插件。
- [ ] 路径攻击：绝对路径、`..`、反斜杠、Windows盘符、UNC、插件根/入口符号链接指向根外，全部`PATH_ESCAPE`且不读根外文件。
- [ ] 哈希与TOCTOU：读写间替换entry（读完字节后换文件），执行与校验仍用同一份pinned bytes；读取前后路径漂移检测到即`INTEGRITY`失败关闭。
- [ ] manifest含`sha256`被`VALIDATION`拒绝；未知字段仅告警。
- [ ] 未入allowlist插件加载拒绝（`DISABLED`）；漂移后拒绝并要求`--refresh`。

### 10.3 端到端集成验收

- [ ] 插件声明（装饰器与`nodes=`两种写法）→`NodeRegistry.snapshot()`+`manager.compose_registry(static)`→`build_graph`→`compile_graph`→`invoke`，在minigraph与可用的langgraph两引擎各跑通一次并断言输出一致。
- [ ] 同名节点冲突（装饰器vs`nodes=`、插件vs静态registry、多候选同名）报错不覆盖。
- [ ] `PluginManager`/CLI磁盘控制面分离：独立CLI`disable`/`reload`后，宿主未`sync_from_disk()`前旧代际仍服务；调用`sync_from_disk()`或`manager.watch()`后新建图生效。
- [ ] CLI`plugin watch`观察磁盘变化不执行插件代码（副作用探针不触发）；`manager.watch()`确实执行`sync_from_disk()`并应用变化。

### 10.4 热插拔四类核心测试

| 类别 | 场景 | 断言 |
|---|---|---|
| 运行中启用 | `disabled -> loaded -> enabled`后宿主同步并构建新图 | 新图解析到新节点；旧图不受影响 |
| 停用后拒绝新建图 | `enable`后`disable`再构图 | 新查找抛`PluginDisabledError`（`DISABLED`）；已编译图仍可用 |
| reload失败回滚 | 坏`api_version`→`API_VERSION`；语法/声明错误→`VALIDATION`；未分类执行期异常→`RELOAD_FAILED` | 状态进`rolled_back`，活动代际仍为旧`sha256`，新构图继续用旧代际，错误码为根因码 |
| 不中断已有线程 | 节点执行阻塞时提交reload/disable | 在途线程正常完成，不被强杀；完成后新图走当前代际 |

### 10.5 并发与代际隔离补充测试

- [ ] 构图屏障：解析多个节点时并发reload/disable，断言整张图只来自一个代际（或整体失败），不混代际。
- [ ] 编译后冻结：编译后改源`GraphSpec.nodes`映射与manager，已编译`CompiledGraph.invoke`仍调用原函数。
- [ ] reload与disable竞态：屏障暂停reload在提交前，执行disable，再放行reload；断言最终`disabled`、reload返回`SUPERSEDED`、没有把插件复活；用`state_version`断言。
- [ ] 模块隔离：旧图阻塞时reload新版本并改模块级变量，断言旧图仍观察旧globals；新图观察新globals。
- [ ] `NodeRegistry.snapshot()`不可变；现有重复注册/未知类型报错语义回归测试保持绿。

### 10.6 兼容基线

- [x] 原型签名按§11冻结并通过上述验收；插件公开 API 已纳入 `docs/.compatibility/baseline-v0.8.0.json`，与 `baseline-v0.7.0.json` 一并由 `check-compatibility.py` 检查。

## 11. v1 API冻结面（原型按此签名与字段实现）

所有公共dataclass为`frozen=True`；JSON字段名与Python字段名一致；后续兼容只允许追加带默认值字段。

```python
# --- 声明与代际 -------------------------------------------------------------
class Plugin:
    name: str
    version: str
    api_version: str            # 默认 "1"
    permissions: tuple[str, ...]  # 只读声明元数据，默认 ()
    nodes: Mapping[str, NodeFactory]  # 只读视图
    def __init__(
        self,
        name: str,
        version: str,
        *,
        api_version: str = "1",
        nodes: Mapping[str, NodeFactory] | None = None,
        permissions: Sequence[str] = (),
    ) -> None: ...

def plugin_node(type_name: str) -> Callable[[NodeFactory], NodeFactory]: ...

@dataclass(frozen=True)
class PluginGeneration:
    version: str
    sha256: str
    module: ModuleType
    factories: Mapping[str, NodeFactory]  # MappingProxyType只读视图
    loaded_at: str

# --- 静态信息与状态 ---------------------------------------------------------
@dataclass(frozen=True)
class PluginInfo:
    name: str
    version: str
    api_version: str
    entry: str = "plugin.py"
    extension_points: tuple[str, ...] = ("node_factory",)
    node_names: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    dynamic_validated: bool = False

@dataclass(frozen=True)
class PluginStatus:
    name: str
    state: str                  # disabled|loaded|enabled|reloading|rolled_back
    enabled: bool
    path: str | None = None
    sha256: str | None = None           # allowlist pinned哈希
    version: str | None = None
    state_version: int = 0
    active_sha256: str | None = None    # 活动代际哈希
    loaded_at: str | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None
    updated_at: str | None = None

# --- 同步与watch事件 --------------------------------------------------------
@dataclass(frozen=True)
class SyncFailure:
    plugin: str
    code: str
    message: str

@dataclass(frozen=True)
class SyncResult:
    applied: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    failures: tuple[SyncFailure, ...] = ()

@dataclass(frozen=True)
class WatchEvent:
    event: str                  # CLI磁盘观察或manager同步控制事件，见§7.4
    ts: str                     # UTC ISO-8601，含done在内每个事件都有
    seq: int                    # 从1递增，含done在内每个事件都有
    source: str                 # "cli" | "manager"
    ok: bool | None = None
    plugin: str | None = None
    state: str | None = None
    sha256: str | None = None
    state_version: int | None = None
    changed: tuple[str, ...] | None = None
    code: str | None = None
    message: str | None = None
    reason: str | None = None
    count: int | None = None
    duration: float | None = None
    details: Mapping[str, Any] | None = None

# --- registry快照 -----------------------------------------------------------
class NodeRegistrySnapshot:
    def resolve(self, type_name: str) -> NodeFactory: ...
    def types(self) -> tuple[str, ...]: ...

# NodeRegistry新增additive方法：
# def snapshot(self) -> NodeRegistrySnapshot

# --- manager ---------------------------------------------------------------
class PluginManager:
    def __init__(self, home: Path, *, app_dir: str = ".loop-graph-core") -> None: ...
    def enable(self, name: str, path: str | Path, *, refresh: bool = False) -> PluginStatus: ...
    def disable(self, name: str) -> PluginStatus: ...
    def reload(self, name: str, *, path: str | Path | None = None) -> PluginStatus: ...
    def status(self, name: str) -> PluginStatus: ...
    def sync_from_disk(self) -> SyncResult: ...
    def watch(self, *, interval: float = 1.0, duration: float = 10.0) -> Iterator[WatchEvent]: ...
    def compose_registry(
        self, static: NodeRegistry | NodeRegistrySnapshot | None = None
    ) -> NodeRegistrySnapshot: ...

# --- 错误 -----------------------------------------------------------------
class PluginError(LoopGraphError):
    code: str
    details: Mapping[str, Any]
    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None: ...

class PluginPathError(PluginError, ConfigFailure):      # 默认code="PATH_ESCAPE"
    ...
class PluginSupersededError(PluginError, ConfigFailure):  # 默认code="SUPERSEDED"
    ...
# 其余子类同类构造，默认code分别为：
# PluginValidationError->VALIDATION、PluginNotFoundError->NOT_FOUND、
# PluginDisabledError->DISABLED、PluginIntegrityError->INTEGRITY、
# PluginReloadError->RELOAD_FAILED、PluginApiVersionError->API_VERSION
```

错误码枚举：`USAGE`/`PATH_ESCAPE`/`INTEGRITY`/`API_VERSION`/`VALIDATION`/`NOT_FOUND`/`DISABLED`/`RELOAD_FAILED`/`SUPERSEDED`（优先级见§7.3）。

## 12. 非目标与残留风险

- 不做插件沙箱、子进程隔离或受限import；后续若要不可信插件，另立ADR设计隔离运行器。
- 不做插件市场、远程仓库拉取、插件间依赖解析。
- v1不开LLM/tool/probe/CLI子命令扩展点；它们各自按需另立ADR，成熟一个加一个。
- 不把插件子命令塞进`loop_graph_core.cli`，保持现有CLI契约原样。

残留风险（已知并接受）：

| 风险 | 现状 | 缓解 |
|---|---|---|
| 同进程受信插件可执行任意代码/访问凭据 | 框架无隔离，约定非强制 | 人工审阅、容器隔离、最小凭据挂载 |
| 路径检查与打开间纯路径竞态 | Windows stdlib无`openat`，不宣称消除 | 前后检查失败关闭+pinned bytes；插件根不做不可信并发写 |
| 无强制unload，旧代际由GC回收 | 长生命周期闭包可能延迟回收 | 运维侧避免在插件内长期持有manager/代际引用 |
| CLI只写磁盘，生效依赖宿主同步 | 不同步就不生效；多宿主最终收敛 | 宿主启动`sync_from_disk()`或`manager.watch()`；监控同步事件 |
| 单文件插件限制 | 目录内辅助模块不可用 | 后续版本再设计多文件打包与哈希清单 |
| 构图后旧图与当前代际并存 | 预期行为，不是bug | 用代际`sha256`与观测span对账 |
| 共享allowlist多宿主最后写入者胜 | 并发CLI写可能覆盖 | allowlist短写+宿主watch日志对账 |
