"""config 骨架测试：默认值、路径解析、未知字段策略、序列化往返、类型驱动解析与不变量。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

import pytest

from loop_graph_core.config import ConfigError, FrameworkConfig


@dataclass(frozen=True)
class Blob:
    """未识别类型的样例：框架不猜测其语义，原样透传。"""

    payload: list[int]


def test_empty_mapping_gives_defaults():
    """空映射 → 默认配置：无知识库根、extra 为空。"""
    cfg = FrameworkConfig.from_mapping({})
    assert cfg == FrameworkConfig()
    assert cfg.knowledge_base_paths == ()
    assert dict(cfg.extra) == {}


def test_paths_mixed_relative_absolute_and_home(tmp_path, monkeypatch):
    """相对路径按 base_dir 解析；绝对路径保留；`~` 展开；单个字符串也接受。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    absolute_root = tmp_path / "abs" / "kb"
    cfg = FrameworkConfig.from_mapping(
        {"knowledge_base_paths": ["rel/kb", str(absolute_root), "~/home-kb"]},
        base_dir=tmp_path,
    )
    assert cfg.knowledge_base_paths == (
        (tmp_path / "rel" / "kb").resolve(),
        absolute_root.resolve(),
        (tmp_path / "home-kb").resolve(),
    )
    single = FrameworkConfig.from_mapping({"knowledge_base_paths": "rel/kb"}, base_dir=tmp_path)
    assert single.knowledge_base_paths == ((tmp_path / "rel" / "kb").resolve(),)


def test_relative_path_without_base_dir_rejected():
    """相对路径没有 base_dir → ConfigError，消息带字段名与 base_dir。"""
    with pytest.raises(ConfigError, match="knowledge_base_paths") as caught:
        FrameworkConfig.from_mapping({"knowledge_base_paths": ["rel/kb"]})
    assert "base_dir" in str(caught.value)


def test_unknown_field_rejected_lists_keys():
    """默认 reject：错误列出未知键与已知键。"""
    with pytest.raises(ConfigError) as caught:
        FrameworkConfig.from_mapping({"mystery": 1})
    message = str(caught.value)
    assert "mystery" in message
    assert "knowledge_base_paths" in message


def test_unknown_field_collected_and_roundtrip(tmp_path):
    """collect：未知键进 extra；往返不丢。"""
    cfg = FrameworkConfig.from_mapping(
        {"unknown_a": 1, "knowledge_base_paths": ["kb"], "unknown_b": {"nested": [1, 2]}},
        base_dir=tmp_path,
        unknown="collect",
    )
    assert dict(cfg.extra) == {"unknown_a": 1, "unknown_b": {"nested": [1, 2]}}
    assert FrameworkConfig.from_mapping(cfg.to_mapping(), unknown="collect") == cfg


def test_to_mapping_roundtrip(tmp_path):
    """to_mapping：已知字段 Path → str、extra 平铺；再解析得到等价配置。"""
    cfg = FrameworkConfig.from_mapping(
        {"knowledge_base_paths": ["a", "b"], "note": "hi"},
        base_dir=tmp_path,
        unknown="collect",
    )
    mapping = cfg.to_mapping()
    assert mapping["knowledge_base_paths"] == [
        str((tmp_path / "a").resolve()),
        str((tmp_path / "b").resolve()),
    ]
    assert mapping["note"] == "hi"
    assert FrameworkConfig.from_mapping(mapping, unknown="collect") == cfg


# --- 未知字段策略与序列化协议 ---------------------------------------------------


@pytest.mark.parametrize("policy", ["reject", "collect"])
@pytest.mark.parametrize("value", [None, 5, [], "x"])
def test_explicit_extra_must_be_mapping(policy, value):
    """显式 extra 非 Mapping：两种未知字段策略下都抛带 extra 字段名的 ConfigError。"""
    with pytest.raises(ConfigError, match="extra"):
        FrameworkConfig.from_mapping({"extra": value}, unknown=policy)


def test_explicit_extra_merges_and_wins():
    """显式 extra 与收集到的未知键合并，同名时显式值优先。"""
    cfg = FrameworkConfig.from_mapping(
        {"extra": {"shared": "explicit", "only": 1}, "shared": "collected", "other": 2},
        unknown="collect",
    )
    assert dict(cfg.extra) == {"shared": "explicit", "other": 2, "only": 1}


def test_to_mapping_uses_nested_extra_for_reserved_keys(tmp_path):
    """与已知字段同名的 extra 键进嵌套表示：顶层已知字段优先，extra 完整可恢复。"""
    cfg = FrameworkConfig.from_mapping(
        {"knowledge_base_paths": ["kb"], "extra": {"knowledge_base_paths": "shadow", "x": 2}},
        base_dir=tmp_path,
    )
    mapping = cfg.to_mapping()
    assert mapping["knowledge_base_paths"] == [str((tmp_path / "kb").resolve())]
    assert mapping["x"] == 2
    assert mapping["extra"] == {"knowledge_base_paths": "shadow"}
    assert FrameworkConfig.from_mapping(mapping, unknown="collect") == cfg


def test_extra_nested_mapping_roundtrip():
    """extra 内嵌同名 Mapping（包括 extra 自身）：嵌套表示无损。"""
    cfg = FrameworkConfig.from_mapping({"extra": {"extra": {"x": 1}, "x": 2}}, unknown="collect")
    assert dict(cfg.extra) == {"extra": {"x": 1}, "x": 2}
    mapping = cfg.to_mapping()
    assert mapping["x"] == 2
    assert mapping["extra"] == {"extra": {"x": 1}}
    assert FrameworkConfig.from_mapping(mapping, unknown="collect") == cfg


def test_extra_conflict_with_subclass_field_roundtrip():
    """与子类字段同名的 extra 键同样进嵌套表示并可恢复。"""

    @dataclass(frozen=True)
    class MyConfig(FrameworkConfig):
        my_field: str = ""

    cfg = MyConfig.from_mapping({"my_field": "real", "extra": {"my_field": "shadow"}})
    assert cfg.my_field == "real"
    assert dict(cfg.extra) == {"my_field": "shadow"}
    mapping = cfg.to_mapping()
    assert mapping["my_field"] == "real"
    assert mapping["extra"] == {"my_field": "shadow"}
    assert MyConfig.from_mapping(mapping, unknown="collect") == cfg


def test_explicit_empty_extra_survives_non_empty_default():
    """显式空映射与「缺省」区分：子类给 extra 非空默认值时，C(extra={}) 无损往返。"""

    @dataclass(frozen=True)
    class DefaultExtraConfig(FrameworkConfig):
        extra: Mapping[str, Any] = field(default_factory=lambda: {"x": 1})

    cfg = DefaultExtraConfig(extra={})
    assert DefaultExtraConfig().extra == {"x": 1}
    assert DefaultExtraConfig.from_mapping(cfg.to_mapping(), unknown="collect") == cfg
    assert DefaultExtraConfig.from_mapping({}, unknown="collect") == DefaultExtraConfig()


# --- 字段集合与类型驱动解析 -----------------------------------------------------


def test_subclass_fields_parse_and_roundtrip(tmp_path):
    """子类字段经 FIELD_PARSERS 解析、自动参与往返；基类调用方不受影响。"""

    @dataclass(frozen=True)
    class MyConfig(FrameworkConfig):
        my_field: str = ""
        FIELD_PARSERS: ClassVar[dict] = {
            **FrameworkConfig.FIELD_PARSERS,
            "my_field": lambda raw, base: str(raw),
        }

    cfg = MyConfig.from_mapping({"my_field": 123, "knowledge_base_paths": ["kb"]}, base_dir=tmp_path)
    assert isinstance(cfg, MyConfig)
    assert cfg.my_field == "123"
    assert cfg.knowledge_base_paths == ((tmp_path / "kb").resolve(),)
    assert MyConfig.from_mapping(cfg.to_mapping(), unknown="collect") == cfg
    with pytest.raises(ConfigError, match="my_field"):
        FrameworkConfig.from_mapping({"my_field": 1})


def test_subclass_fields_parse_by_type_hint(tmp_path):
    """类型驱动解析：int / str / bool / float / Path / tuple 按注解恢复，非法值带字段名。"""

    @dataclass(frozen=True)
    class TypedConfig(FrameworkConfig):
        retries: int = 3
        label: str = "x"
        enabled: bool = False
        ratio: float = 1.0
        home: Path = Path(".")
        tags: tuple[str, ...] = ()

    cfg = TypedConfig.from_mapping(
        {"retries": 5, "label": "y", "enabled": True, "ratio": 2, "home": "kb", "tags": ["a", "b"]},
        base_dir=tmp_path,
    )
    assert cfg.retries == 5
    assert cfg.label == "y"
    assert cfg.enabled is True
    assert type(cfg.ratio) is float and cfg.ratio == 2.0  # 整数提升为 float
    assert cfg.home == (tmp_path / "kb").resolve()
    assert cfg.tags == ("a", "b")
    assert TypedConfig.from_mapping(cfg.to_mapping(), unknown="collect") == cfg
    for bad in ({"retries": True}, {"enabled": 1}, {"label": 1}, {"ratio": "x"}):
        with pytest.raises(ConfigError, match=next(iter(bad))):
            TypedConfig.from_mapping(bad, base_dir=tmp_path)


def test_nested_tuple_parsing_is_symmetric(tmp_path):
    """tuple[tuple[int, int], ...] / tuple 内 Path / default_factory=tuple 往返类型不变。"""

    @dataclass(frozen=True)
    class NestedConfig(FrameworkConfig):
        pairs: tuple[tuple[int, int], ...] = ()
        roots: tuple[Path, ...] = ()
        tags: tuple[str, ...] = field(default_factory=tuple)

    cfg = NestedConfig.from_mapping(
        {"pairs": [[1, 2], [3, 4]], "roots": ["a", "b"], "tags": ["t"]},
        base_dir=tmp_path,
    )
    assert cfg.pairs == ((1, 2), (3, 4))
    assert cfg.roots == ((tmp_path / "a").resolve(), (tmp_path / "b").resolve())
    assert cfg.tags == ("t",)
    mapping = cfg.to_mapping()
    assert mapping["pairs"] == [[1, 2], [3, 4]]
    assert mapping["roots"] == [str((tmp_path / "a").resolve()), str((tmp_path / "b").resolve())]
    assert mapping["tags"] == ["t"]
    again = NestedConfig.from_mapping(mapping, unknown="collect")
    assert again == cfg
    with pytest.raises(ConfigError, match="pairs"):
        NestedConfig.from_mapping({"pairs": [[1]]})


def test_unrecognized_types_pass_through():
    """未识别类型原样保留（复杂嵌套需注册可逆解析器）。"""

    @dataclass(frozen=True)
    class OpaqueConfig(FrameworkConfig):
        blob: Blob = field(default_factory=lambda: Blob([1]))
        numbers: list[int] = field(default_factory=list)

    blob = Blob([2, 3])
    cfg = OpaqueConfig.from_mapping({"blob": blob, "numbers": [4, 5]})
    assert cfg.blob is blob
    assert cfg.numbers == [4, 5]
    assert OpaqueConfig.from_mapping(cfg.to_mapping(), unknown="collect") == cfg


def test_mapping_hint_validates_shape_and_passes_values():
    """Mapping 注解只校验形状、值透传（不深入解释）。"""

    @dataclass(frozen=True)
    class MetaConfig(FrameworkConfig):
        meta: Mapping[str, Any] = field(default_factory=dict)

    payload = {"k": [1, 2]}
    cfg = MetaConfig.from_mapping({"meta": payload})
    assert cfg.meta is payload
    with pytest.raises(ConfigError, match="meta"):
        MetaConfig.from_mapping({"meta": "not-a-mapping"})


def test_init_false_fields_are_not_public():
    """对外字段集合只含 init=True：派生字段不解析 / 不序列化，显式输入按未知字段处理。"""

    @dataclass(frozen=True)
    class DerivedConfig(FrameworkConfig):
        derived: int = field(default=1, init=False)

    cfg = DerivedConfig.from_mapping({})
    assert cfg.derived == 1
    assert "derived" not in cfg.to_mapping()
    assert DerivedConfig.from_mapping(cfg.to_mapping(), unknown="collect") == cfg
    with pytest.raises(ConfigError, match="derived"):
        DerivedConfig.from_mapping({"derived": 2})
    collected = DerivedConfig.from_mapping({"derived": 2}, unknown="collect")
    assert dict(collected.extra) == {"derived": 2}
    assert DerivedConfig.from_mapping(collected.to_mapping(), unknown="collect") == collected


def test_init_false_forward_reference_does_not_block_construction():
    """init=False 字段的不可解析前向引用不影响对外字段的解析、构造与序列化。"""

    @dataclass(frozen=True)
    class CachedConfig(FrameworkConfig):
        cached: Unavailable = field(init=False, default=None)  # noqa: F821 - 故意不可解析

    cfg = CachedConfig.from_mapping({})
    assert cfg.cached is None
    assert "cached" not in cfg.to_mapping()
    assert CachedConfig.from_mapping(cfg.to_mapping(), unknown="collect") == cfg


def test_unresolvable_annotation_falls_back_per_field(tmp_path):
    """整体注解解析失败时逐字段回退：对外字段照常按类型解析。"""

    @dataclass(frozen=True)
    class MixedConfig(FrameworkConfig):
        home: Path = Path(".")
        cached: Unavailable = field(init=False, default=None)  # noqa: F821 - 故意不可解析

    cfg = MixedConfig.from_mapping({"home": "kb"}, base_dir=tmp_path)
    assert cfg.home == (tmp_path / "kb").resolve()
    assert "cached" not in cfg.to_mapping()


# --- 路径不变量与异常包装 -------------------------------------------------------


def test_path_defaults_parsed_and_invariant_enforced(tmp_path):
    """缺省值也经解析；成功构造的配置无需 base_dir 即可往返；直接构造违规值报错。"""

    @dataclass(frozen=True)
    class HomeConfig(FrameworkConfig):
        home: Path = Path(".")

    with pytest.raises(ConfigError, match="home"):
        HomeConfig.from_mapping({})  # 相对默认值缺 base_dir
    with pytest.raises(ConfigError, match="home"):
        HomeConfig()  # 直接构造同样逃不掉
    cfg = HomeConfig.from_mapping({}, base_dir=tmp_path)
    assert cfg.home == tmp_path.resolve()
    assert HomeConfig.from_mapping(cfg.to_mapping(), unknown="collect") == cfg
    explicit = HomeConfig.from_mapping({"home": "kb"}, base_dir=tmp_path)
    assert explicit.home == (tmp_path / "kb").resolve()
    with pytest.raises(ConfigError, match="home"):
        HomeConfig(home=Path("relative"))
    with pytest.raises(ConfigError, match="knowledge_base_paths"):
        FrameworkConfig(knowledge_base_paths=(Path("relative"),))
    with pytest.raises(ConfigError, match="knowledge_base_paths"):
        FrameworkConfig(knowledge_base_paths=(tmp_path, tmp_path))


def test_expanduser_failure_wrapped_with_field_name(tmp_path, monkeypatch):
    """expanduser 的 RuntimeError 包装成带字段名的 ConfigError，保留 __cause__。"""

    def boom(self):
        raise RuntimeError("expand failed")

    monkeypatch.setattr(Path, "expanduser", boom)
    with pytest.raises(ConfigError, match="knowledge_base_paths") as caught:
        FrameworkConfig.from_mapping({"knowledge_base_paths": [str(tmp_path / "kb")]})
    assert isinstance(caught.value.__cause__, RuntimeError)


def test_resolve_failure_wrapped_with_field_name(tmp_path, monkeypatch):
    """resolve 的 OSError 包装成带字段名的 ConfigError，保留 __cause__。"""

    def boom(self, *args, **kwargs):
        raise OSError("resolve failed")

    monkeypatch.setattr(Path, "resolve", boom)
    with pytest.raises(ConfigError, match="knowledge_base_paths") as caught:
        FrameworkConfig.from_mapping({"knowledge_base_paths": [str(tmp_path)]})
    assert isinstance(caught.value.__cause__, OSError)


def test_base_dir_expanduser_overflow_wrapped(monkeypatch):
    """base_dir 解析的 OverflowError 也包装为带 base_dir 的 ConfigError，保留 __cause__。"""

    def boom(self):
        raise OverflowError("expand overflow")

    monkeypatch.setattr(Path, "expanduser", boom)
    with pytest.raises(ConfigError, match="base_dir") as caught:
        FrameworkConfig.from_mapping({}, base_dir=".")
    assert isinstance(caught.value.__cause__, OverflowError)


def test_float_overflow_wrapped_with_field_name():
    """float 转换的 OverflowError 包装成带字段名的 ConfigError，保留 __cause__。"""

    @dataclass(frozen=True)
    class FloatConfig(FrameworkConfig):
        ratio: float = 1.0

    with pytest.raises(ConfigError, match="ratio") as caught:
        FloatConfig.from_mapping({"ratio": 10**400})
    assert isinstance(caught.value.__cause__, OverflowError)


def test_invalid_types_rejected_with_field_name(tmp_path):
    """非法类型 → ConfigError，消息带字段名；直接构造也校验。"""
    with pytest.raises(ConfigError, match="knowledge_base_paths"):
        FrameworkConfig.from_mapping({"knowledge_base_paths": ["ok", None]}, base_dir=tmp_path)
    with pytest.raises(ConfigError, match="knowledge_base_paths"):
        FrameworkConfig.from_mapping({"knowledge_base_paths": [""]})
    with pytest.raises(ConfigError, match="knowledge_base_paths"):
        FrameworkConfig.from_mapping({"knowledge_base_paths": 42})
    with pytest.raises(ConfigError, match="knowledge_base_paths"):
        FrameworkConfig(knowledge_base_paths=("not-a-path",))
    with pytest.raises(ConfigError, match="extra"):
        FrameworkConfig(extra=["not", "a", "mapping"])


def test_paths_deduped_preserving_order(tmp_path):
    """重复路径只保留一次（resolve 后比较，保序）。"""
    kb = tmp_path / "kb"
    other = tmp_path / "other"
    cfg = FrameworkConfig.from_mapping(
        {"knowledge_base_paths": [str(kb), str(other), str(kb / ".." / "kb"), "./kb", str(kb)]},
        base_dir=tmp_path,
    )
    assert cfg.knowledge_base_paths == (kb.resolve(), other.resolve())


def test_extra_frozen_at_construction():
    """extra 构造时拷入并冻结：事后修改原 dict 或 cfg.extra 都不影响配置。"""
    source = {"a": 1}
    cfg = FrameworkConfig(extra=source)
    source["b"] = 2
    assert dict(cfg.extra) == {"a": 1}
    with pytest.raises(TypeError):
        cfg.extra["c"] = 3


def test_unknown_policy_and_mapping_input_validated():
    """unknown 只接受 reject / collect；data 必须是 Mapping。"""
    with pytest.raises(ConfigError, match="unknown"):
        FrameworkConfig.from_mapping({}, unknown="explode")
    with pytest.raises(ConfigError, match="Mapping"):
        FrameworkConfig.from_mapping(["not", "a", "mapping"])
