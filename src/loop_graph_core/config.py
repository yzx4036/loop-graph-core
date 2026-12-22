"""通用对外配置骨架（#15 · 迭代 17）：核心字段由框架定义，下游用子类加字段。

- `FrameworkConfig` 是 frozen dataclass：首批字段只有 `knowledge_base_paths`
  （上下文检索的额外知识库根），其余能力留扩展点；
- `from_mapping` / `to_mapping` 负责映射与配置对象之间的解析与往返；
- 对外字段 = `dataclasses.fields(cls)` 中 `init=True` 的字段：子类新增字段自动生效，
  `init=False` 的派生字段不参与解析与序列化；
- 解析由类型注解驱动（`typing.get_type_hints`）：Path / str / int / float / bool /
  `tuple[...]` 内建支持，Mapping 与 Any 透传，其余类型原样保留；复杂嵌套请在
  `FIELD_PARSERS` 注册可逆解析器；
- 未知字段默认拒绝；`unknown="collect"` 时收进 `extra`，保证「旧框架 + 新配置」不丢数据；
- 路径不变量：成功构造的配置里 Path 一律绝对、归一化、去重保序；
- 纯数据、零依赖：不自动从环境变量加载配置、不碰凭据、不联网
  （`~` 展开只经标准库 `expanduser` 读取系统用户目录信息）。
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import MISSING, Field, dataclass, field, fields
from pathlib import Path
from types import MappingProxyType
from typing import Any, ClassVar, Literal, get_args, get_origin, get_type_hints

from .errors import ConfigFailure


class ConfigError(ValueError, ConfigFailure):
    """配置解析 / 校验失败（未知字段、非法路径、类型不符）；消息带字段名。"""


#: 字段没有显式缺省值时的哨兵（此时缺键即报「缺少必填字段」）。
_NO_DEFAULT = object()


# --- 字段集合与类型注解 -------------------------------------------------------


def _public_fields(cls: type) -> tuple[Field[Any], ...]:
    """对外配置字段集合：`init=True` 的 dataclass 字段（解析 / 未知键 / 序列化共用）。"""
    return tuple(item for item in fields(cls) if item.init)


def _type_hints(cls: type) -> dict[str, Any]:
    """解析对外字段的类型注解；整体失败时逐类、逐字段回退。

    `get_type_hints` 会解析全部注解：仅供 `init=False` 派生字段使用的不可解析
    前向引用会拖垮整个配置。回退时按 MRO 逐类解析，单字段仍无法解析就按
    `Any` 透传（该字段照常构造与序列化）。
    """
    try:
        return get_type_hints(cls)
    except (NameError, TypeError):
        pass
    hints: dict[str, Any] = {}
    for base in reversed(cls.__mro__):
        if base is object:
            continue
        try:
            hints.update(get_type_hints(base))
            continue
        except (NameError, TypeError):
            pass
        module = sys.modules.get(base.__module__)
        globalns = vars(module) if module is not None else {}
        for name, annotation in vars(base).get("__annotations__", {}).items():
            if not isinstance(annotation, str):
                hints[name] = annotation
                continue
            try:
                # 与 get_type_hints 同口径：注解来自开发者代码，在声明类的模块命名空间求值。
                hints[name] = eval(annotation, globalns)
            except Exception:  # noqa: BLE001 - 解析不了的注解按 Any 透传
                hints[name] = Any
    return hints


def _field_default(item: Field[Any]) -> Any:
    """字段缺省值：显式 default 或调用 default_factory；必填字段返回哨兵。"""
    if item.default is not MISSING:
        return item.default
    if item.default_factory is not MISSING:
        return item.default_factory()
    return _NO_DEFAULT


# --- 值解析 -------------------------------------------------------------------


def _parse_path(raw: Any, base_dir: Path | None) -> Path:
    """把单个路径值解析成绝对 `Path`：`~` 展开、相对路径基于 `base_dir`、`resolve()` 归一化。"""
    if isinstance(raw, os.PathLike):
        raw = os.fspath(raw)
    if not isinstance(raw, str):
        raise ConfigError(f"路径必须是字符串或 Path：{raw!r}")
    if not raw.strip():
        raise ConfigError(f"路径不能为空：{raw!r}")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        if base_dir is None:
            raise ConfigError(f"相对路径需要 base_dir：{raw!r}")
        path = Path(base_dir) / path
    return path.resolve()


def _dedupe(paths: Iterable[Path]) -> tuple[Path, ...]:
    """保序去重。"""
    seen: set[Path] = set()
    result: list[Path] = []
    for path in paths:
        if path not in seen:
            seen.add(path)
            result.append(path)
    return tuple(result)


def _parse_paths(raw: Any, base_dir: Path | None) -> tuple[Path, ...]:
    """把字符串 / `Path` / 序列解析成去重保序的绝对路径元组（空序列得到空元组）。"""
    if isinstance(raw, (str, os.PathLike)):
        items: Iterable[Any] = (raw,)
    elif isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        items = raw
    else:
        raise ConfigError(f"路径字段必须是字符串 / Path / 序列：{raw!r}")
    return _dedupe(_parse_path(item, base_dir) for item in items)


def _parse_typed(raw: Any, hint: Any, base_dir: Path | None) -> Any:
    """按类型注解解析值。

    内建支持：Path（路径解析）、str、int、float、bool、`tuple[A, ...]`（同质序列，
    Path 元素去重保序）、`tuple[A, B]`（定长逐元素）；Mapping 只校验形状、值透传；
    Any 与其余类型（含联合类型）原样返回：框架不猜测语义，复杂嵌套请注册可逆解析器。
    """
    if hint is Any:
        return raw
    if hint is Path:
        return _parse_path(raw, base_dir)
    if hint is str:
        if not isinstance(raw, str):
            raise ConfigError(f"期望 str：{raw!r}")
        return raw
    if hint is bool:
        if not isinstance(raw, bool):
            raise ConfigError(f"期望 bool：{raw!r}")
        return raw
    if hint is int:
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ConfigError(f"期望 int：{raw!r}")
        return raw
    if hint is float:
        # 接受整数提升为 float（bool 是 int 子类，语义上仍拒绝）。
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ConfigError(f"期望 float：{raw!r}")
        return float(raw)
    origin = get_origin(hint)
    if origin is tuple:
        if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
            raise ConfigError(f"期望序列：{raw!r}")
        items = tuple(raw)
        args = get_args(hint)
        if not args:
            return items
        if len(args) == 2 and args[1] is Ellipsis:
            parsed = tuple(_parse_typed(item, args[0], base_dir) for item in items)
            return _dedupe(parsed) if args[0] is Path else parsed
        if len(items) != len(args):
            raise ConfigError(f"期望 {len(args)} 个元素：{raw!r}")
        return tuple(_parse_typed(item, arg, base_dir) for item, arg in zip(items, args))
    base = origin if origin is not None else hint
    if isinstance(base, type) and issubclass(base, Mapping):
        if not isinstance(raw, Mapping):
            raise ConfigError(f"期望 Mapping：{raw!r}")
        return raw
    return raw


def _serialize(value: Any, hint: Any) -> Any:
    """按类型注解做对称序列化：Path → str，tuple → list；其余原样（Mapping 不深入）。"""
    if hint is Path and isinstance(value, Path):
        return str(value)
    origin = get_origin(hint)
    if origin is tuple and isinstance(value, tuple):
        args = get_args(hint)
        if not args:
            return list(value)
        if len(args) == 2 and args[1] is Ellipsis:
            return [_serialize(item, args[0]) for item in value]
        return [_serialize(item, arg) for item, arg in zip(value, args)]
    return value


def _parse_field(
    name: str,
    raw: Any,
    hint: Any,
    parser: Callable[[Any, Path | None], Any] | None,
    base_dir: Path | None,
) -> Any:
    """解析单个字段：注册解析器优先，其次按类型注解；异常统一加字段名前缀。

    内建解析可预期的 TypeError / ValueError / RuntimeError / OSError / OverflowError
    都会被包装成带字段名的 `ConfigError`（保留 `__cause__`）。
    自定义解析器契约相同：抛 `ConfigError` 或上述异常（会被包装），
    其他异常原样上抛；消息里不要再自带字段名（避免重复前缀）。
    """
    try:
        if parser is not None:
            return parser(raw, base_dir)
        return _parse_typed(raw, hint, base_dir)
    except ConfigError as exc:
        raise ConfigError(f"{name}: {exc}") from exc
    except (TypeError, ValueError, RuntimeError, OSError, OverflowError) as exc:
        raise ConfigError(f"{name}: {exc}") from exc


# --- 配置对象 -----------------------------------------------------------------


@dataclass(frozen=True)
class FrameworkConfig:
    """框架对外配置：核心字段 + 下游扩展。

    下游扩展方式：子类加字段（`fields(cls)` 自动参与解析与往返，可配
    `FIELD_PARSERS` 注册可逆解析器），或用 `extra` 兜底未知字段。
    构造时校验路径不变量，并把 `knowledge_base_paths` 冻结为元组、`extra`
    拷入并冻结为只读映射；子类覆盖 `__post_init__` 时必须调用 `super()`。
    """

    #: 上下文检索额外使用的知识库根（绝对路径，去重保序）。
    knowledge_base_paths: tuple[Path, ...] = ()

    #: 未识别字段（`unknown="collect"` 时收集），键为原始字段名。
    extra: Mapping[str, Any] = field(default_factory=dict)

    #: 类级：字段名 → 解析器 `(raw, base_dir) -> 值`；子类可扩展 / 覆盖。
    FIELD_PARSERS: ClassVar[Mapping[str, Callable[[Any, Path | None], Any]]] = {
        "knowledge_base_paths": _parse_paths,
    }

    def __post_init__(self) -> None:
        """构造期校验并冻结（与 `from_mapping` 同口径）。

        - 每个对外字段按同一解析器 / 类型注解复检：值必须已是规范形式
          （Path 绝对、归一化、序列去重保序），否则 `ConfigError`（带字段名）；
          直接构造绕不过去；
        - `extra` 必须是 Mapping，构造时拷入并冻结为只读映射。
        """
        hints = _type_hints(type(self))
        for item in _public_fields(type(self)):
            if item.name == "extra":
                continue
            value = getattr(self, item.name)
            canonical = _parse_field(
                item.name,
                value,
                hints.get(item.name, Any),
                type(self).FIELD_PARSERS.get(item.name),
                None,
            )
            if canonical != value:
                raise ConfigError(
                    f"{item.name}: 必须是规范形式（绝对路径、归一化、去重保序）：{value!r}"
                )
        if not isinstance(self.extra, Mapping):
            raise ConfigError(f"extra 必须是 Mapping：{self.extra!r}")
        object.__setattr__(self, "extra", MappingProxyType(dict(self.extra)))

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any],
        *,
        base_dir: str | Path | None = None,
        unknown: Literal["reject", "collect"] = "reject",
    ) -> FrameworkConfig:
        """从映射构造配置。

        - 字段集合 = `dataclasses.fields(cls)` 中 `init=True` 的字段（子类自动生效）；
          `init=False` 的派生字段若显式出现在输入里，按未知字段策略处理；
        - `unknown="reject"`（默认）对未知键抛 `ConfigError`（列出未知与已知键）；
          `unknown="collect"` 把未知键并入 `extra`；映射里显式 `extra` 必须是
          Mapping（否则无论策略都抛带 `extra` 字段名的错误），它与收集到的未知键
          合并、显式内容优先；
        - `base_dir` 是相对路径的基准目录：缺省字段同样经解析，相对路径缺它即报错；
        - 解析器异常统一加字段名前缀后重抛为 `ConfigError`。
        """
        if unknown not in ("reject", "collect"):
            raise ConfigError(f"unknown 必须是 'reject' 或 'collect'：{unknown!r}")
        if not isinstance(data, Mapping):
            raise ConfigError(f"配置必须是 Mapping：{data!r}")
        base: Path | None
        if base_dir is None:
            base = None
        elif isinstance(base_dir, (str, os.PathLike)):
            try:
                base = Path(base_dir).expanduser()
            except (TypeError, ValueError, RuntimeError, OSError, OverflowError) as exc:
                raise ConfigError(f"base_dir: 无法解析：{base_dir!r}（{exc}）") from exc
        else:
            raise ConfigError(f"base_dir 必须是路径：{base_dir!r}")

        declared = _public_fields(cls)
        known = {item.name for item in declared}
        unknown_keys = [key for key in data if key not in known]
        if unknown_keys and unknown == "reject":
            raise ConfigError(f"未知配置字段：{unknown_keys!r}；已知字段：{sorted(known)!r}")

        extra: dict[str, Any] = {key: data[key] for key in unknown_keys}
        explicit_extra = "extra" in data
        if explicit_extra:
            explicit = data["extra"]
            if not isinstance(explicit, Mapping):
                raise ConfigError(f"extra 必须是 Mapping：{explicit!r}")
            extra = {**extra, **explicit}  # 嵌套 / 显式 extra 优先于顶层未知键

        hints = _type_hints(cls)
        kwargs: dict[str, Any] = {}
        for item in declared:
            if item.name == "extra":
                continue
            if item.name in data:
                raw = data[item.name]
            else:
                raw = _field_default(item)
                if raw is _NO_DEFAULT:
                    raise ConfigError(f"{item.name}: 缺少必填字段")
            kwargs[item.name] = _parse_field(
                item.name,
                raw,
                hints.get(item.name, Any),
                cls.FIELD_PARSERS.get(item.name),
                base,
            )
        if extra or explicit_extra:
            # 显式空映射也要传入：区别于「缺省」，子类可能给 extra 非空默认值。
            kwargs["extra"] = extra
        return cls(**kwargs)

    def to_mapping(self) -> dict[str, Any]:
        """输出普通映射（序列化协议）。

        - 已知字段（`init=True`）按类型注解对称序列化（Path → str、tuple → list）；
        - `extra` 中不与已知字段（含 `extra` 自身）冲突的键平铺到顶层；
        - 冲突键与字面 `extra` 键放进嵌套 `"extra": {...}` 表示，保证无损还原；
        - 对任意成功构造的配置：`type(cfg).from_mapping(cfg.to_mapping(),
          unknown="collect") == cfg`；反向 mapping → config 会规范化（补默认字段、
          路径解析），不保证逐字相等。
        """
        hints = _type_hints(type(self))
        declared = _public_fields(type(self))
        known = {item.name for item in declared}
        result: dict[str, Any] = {
            key: value for key, value in self.extra.items() if key not in known
        }
        for item in declared:
            if item.name == "extra":
                continue
            result[item.name] = _serialize(getattr(self, item.name), hints.get(item.name, Any))
        nested = {key: value for key, value in self.extra.items() if key in known}
        extra_default = next(
            (_field_default(item) for item in declared if item.name == "extra"), _NO_DEFAULT
        )
        if nested or self.extra != extra_default:
            # 与字段默认值比较：显式空映射也输出，避免被非空默认值覆盖。
            result["extra"] = nested
        return result
