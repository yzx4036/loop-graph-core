# 14 通用对外配置骨架（#15 · 迭代 17）
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 目标：给下游一个**可扩展的对外配置**：核心字段由框架定义，下游用子类加字段、用 `extra` 兜底未知字段。
> 首批字段：`knowledge_base_paths`（上下文检索的额外知识库根）。
> 原则沿用 design-freeze：框架只提供机制，不为单个下游加长期旋钮。

## 模块 `config.py`

```python
class ConfigError(ValueError): ...

@dataclass(frozen=True)
class FrameworkConfig:
    """框架对外配置：核心字段 + 下游扩展。"""

    knowledge_base_paths: tuple[Path, ...] = ()

    #: 未识别字段（unknown="collect" 时收集），键为原始字段名。
    extra: Mapping[str, Any] = field(default_factory=dict)

    #: 类级：字段名 → 解析器 `(raw, base_dir) -> 值`；子类可扩展/覆盖。
    FIELD_PARSERS: ClassVar[Mapping[str, Callable[[Any, Path | None], Any]]] = {
        "knowledge_base_paths": _parse_paths,
    }

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any], *,
                     base_dir: str | Path | None = None,
                     unknown: Literal["reject", "collect"] = "reject") -> FrameworkConfig

    def to_mapping(self) -> dict[str, Any]
```

### 语义

- **字段发现**：对外字段集合 = `dataclasses.fields(cls)` 里 `init=True` 的字段（子类自动生效，不硬编码字段名）；`init=False` 的派生字段不参与解析与序列化，显式出现在输入里时按未知字段策略处理。
- **未知字段**：`reject`（默认）→ `ConfigError` 列出未知键与已知键；`collect` → 并入 `extra`。mapping 里显式 `extra` 必须是 Mapping（否则无论哪种策略都抛带 `extra` 字段名的 `ConfigError`），它与收集到的未知键合并、嵌套 / 显式内容优先。
- **路径**：
  - 字符串/`Path`/序列都接受；`~` 展开（标准库 `expanduser`，读取系统用户目录信息）；
  - 相对路径必须给 `base_dir`（否则 `ConfigError`），按 `base_dir` 解析为绝对路径；
  - 绝对路径原样（`resolve()` 归一化）；
  - 去重（保序），空字符串报错；
  - **不变量**：成功构造的配置里所有 Path 一律绝对、归一化、去重保序。`__post_init__` 与 `from_mapping` 同口径复检，直接构造违规值（相对 / 未归一化 / 重复）同样抛 `ConfigError`（带字段名）。
- **缺省值**：缺失字段的缺省值同样经解析：有 `base_dir` 时解析，无 `base_dir` 且是相对路径则报错（不产出无法按约定往返的配置）。
- **类型校验**：构造期（`__post_init__`）按类型注解复检每个对外字段，并校验 `extra` 是 Mapping；错误消息带字段名。
- **异常契约**：内建解析可预期的 TypeError / ValueError / RuntimeError / OSError / OverflowError 统一包装为带字段名的 `ConfigError`（保留 `__cause__`）。自定义解析器契约相同：抛 `ConfigError` 或上述异常（会被包装），其他异常原样上抛，消息里不要自带字段名。
- **往返（序列化协议）**：
  - `to_mapping()` 输出已知字段（按类型注解对称序列化：Path → `str`、tuple → list）；
  - `extra` 中不与已知字段（含 `extra` 自身）冲突的键平铺到顶层；
  - 冲突键与字面 `extra` 键放进嵌套 `"extra": {...}` 表示，保证无损还原；
  - 对任意成功构造的配置：`type(cfg).from_mapping(cfg.to_mapping(), unknown="collect") == cfg`；
  - 反向 mapping → config 会规范化（补默认字段、路径解析），不保证逐字相等。
- **子类扩展**：

  ```python
  @dataclass(frozen=True)
  class MyConfig(FrameworkConfig):
      my_field: str = ""
      FIELD_PARSERS = {**FrameworkConfig.FIELD_PARSERS, "my_field": lambda raw, base: str(raw)}
  ```

  子类字段自动参与解析与往返；`extra` 保证「旧框架 + 新配置」不丢数据。
- **类型驱动解析**（`typing.get_type_hints(cls)`，不再按缺省值推断形状）：
  - 内建支持：`Path`、`str`、`int`、`float`、`bool`、`tuple[A, ...]`（同质序列，Path 元素去重保序）、`tuple[A, B]`（定长逐元素）；
  - `int` 拒绝 bool；`float` 接受整数并提升为 float（拒绝 bool）；
  - `Mapping` 只校验形状、值透传；`Any` 透传；
  - 其余类型（含联合类型如 `str | None`）原样保留：框架不猜测语义，**复杂嵌套需在 `FIELD_PARSERS` 注册可逆解析器**。

## 上下文检索接入

- `context.search_files(root, ...)`：`root` 允许是单个根或**根序列**。
  - 单根：检索语义不变；注意 `Match.to_dict()` 固定含 `root`（单根为 `None`），依赖旧三键集合的消费者需同步。
  - 多根：逐个搜索并聚合（按根顺序、每根内按路径排序），`Match` 增加 `root: str | None = None` 字段（多根时填该匹配所属根，单元素根序列也按多根模式填充）。这是 0.x 的加法式 API 变更。
- `DocIndex(root)` 同样接受根序列：内部对每个根建索引。
  - `section(title)` 保持返回 `str | None`：按根顺序、文档顺序取第一个命中标题的正文（旧调用方兼容）。
  - `search(keyword)` 返回 `Match`，多根时带 `root`。
  - 若将来确需追踪段落来源，增加独立的来源查询接口，不改 `section` 的返回类型。

## 候选字段审计（结论：只开放一个，其余留扩展点）

| 候选 | 结论 |
|---|---|
| `knowledge_base_paths` | **本迭代开放**（本票需求） |
| llm（provider/model/base_url/timeout） | 留扩展点：已有 `LOOP_LLM_*` 环境变量，配置到环境的显式映射后置 |
| engine / lock_timeout / state_max_bytes / artifact_dir | 留扩展点：现有环境变量或运行时参数已覆盖 |
| tool_loop / monitor / debug / patch_bin / redact | 留扩展点：各模块已有自己的 Config 对象，统一收进全局配置无需求证据 |
| auto_approve | 不开放（涉及门禁，需单独设计） |

判据：没有真实下游用例的字段不提前开放（框架简约原则）；`extra` + 子类已经覆盖所有下游自定义。

## 测试矩阵（`tests/test_config.py` / `tests/test_context.py`）

| 用例 | 判据 |
|---|---|
| 空映射 → 默认配置 | knowledge_base_paths == () |
| 混合相对/绝对路径 + `~` | 相对按 base_dir；绝对保留；展开 |
| 无 base_dir 的相对路径 | ConfigError |
| 未知字段 reject | 错误列出键 |
| 未知字段 collect | 进 extra；往返不丢 |
| 显式 extra 非 Mapping | reject / collect 均 ConfigError，消息含 `extra` |
| 保留键（extra 自身 / 与已知字段或子类字段同名） | 嵌套表示；`from_mapping(cfg.to_mapping(), unknown="collect") == cfg` 且原始 extra 完整 |
| to_mapping 往返 | `from_mapping(cfg.to_mapping(), unknown="collect") == cfg` |
| 子类扩展字段 | 往返不丢、旧调用方不受影响 |
| 类型驱动解析 | int/str/bool/float/Path/tuple 按注解恢复；int 拒绝 bool；float 接受整数 |
| 嵌套 tuple / tuple 内 Path / default_factory=tuple | 序列化与恢复对称，类型不变 |
| 未识别类型 / Mapping | 透传；Mapping 只校验形状 |
| init=False 派生字段 | 不解析 / 不序列化；显式输入按未知字段策略 |
| 非法类型 | 字符串路径列表里混 None 等 → ConfigError 带字段名 |
| 去重 | 重复路径只保留一次（保序） |
| 缺省 Path 值 | 无 base_dir 的相对默认值 → ConfigError；有 base_dir 解析后可无参往返 |
| 直接构造违规路径 | 相对 / 未归一化 / 重复 → ConfigError |
| 异常包装 | expanduser→RuntimeError、resolve→OSError、float→OverflowError 均转 ConfigError 且保留 `__cause__` |
| context 多根 | 多根命中带 root；单根检索语义不变（`to_dict` 固定含 root=None） |
| 跨根同名标题 | `section` 返回根顺序上的首根正文（字符串接口） |

## 非目标

- 不做全局单例、不自动读环境变量（纯数据 + 显式传入）。
- 不引入第三方配置库（零运行时依赖）。
