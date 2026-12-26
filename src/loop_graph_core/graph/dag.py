"""per-task DAG：单个任务自带的节点表 + 静态边 + 条件转移，编译成 `GraphSpec`。

定位与边界：

- **纯数据 + 校验 + 构图**：DAG 规格可 JSON 往返、可存进 state
  （`DAG_STATE_KEY`）；执行仍交给现有引擎（minigraph / langgraph 双引擎只认编译
  后的 `GraphSpec`），本模块不引入任何执行逻辑。
- **下游扩展面**：节点类型（`NodeRegistry`）、命名判定函数（`PredicateRegistry`，
  DAG JSON 里写 `{"when": "名字"}` 保持可序列化）、任意元数据（`DagNode.params` /
  `DagSpec.metadata`，往返不丢）。框架不含任何业务节点与业务判定。
- **必须无环**：条件转移只做向前分流；需要迭代时由外层迭代图驱动同一 DAG 多次。
- **门禁不可绕过**：`build_graph(required=...)` 校验下游声明的门禁节点确实在图里。

校验共 9 条（schema 版本、entry、重复 / 自环、悬空引用、环、不可达、同源双出边、
equals/one_of/when 恰好一个、同源多转移按声明顺序首个命中），错误消息带节点 id 与边。
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from ..redact import redact_secrets
from .spec import END, GraphSpec, GraphSpecError, NodeFn, RouterFn

#: DAG JSON 规格的现行版本号（更高版本由 `from_dict` 明确拒绝）。
DAG_SCHEMA_VERSION = 1
#: DAG 规格在 state 里的键（下游 inspect 直接读 `state["dag"]`）。
DAG_STATE_KEY = "dag"
#: `DagSpec.from_dict` 接受的顶层键：未知键直接拒绝（G13）。
SPEC_KEYS = frozenset({"schema_version", "entry", "nodes", "edges", "transitions", "metadata"})

#: 「未给出」哨兵：区分 equals 缺省与显式 equals=None / False / 0。
_UNSET = object()


class DagError(GraphSpecError):
    """DAG 规格非法：JSON 形状、悬空引用、环、不可达节点、未知节点类型等。"""


class DagRoutingError(DagError):
    """条件转移全部未命中（运行时错误）：消息含 source、key 与实际值。"""


@dataclass(frozen=True)
class DagTransition:
    """一条条件转移：`source` 执行完后选 `target`。

    `equals` / `one_of` / `when` 恰好给一个（由校验保证）：

    - `equals`：按 `state[key]` 精确匹配单个值；缺省是模块级哨兵 `_UNSET`，
      因此显式的 `None` / `False` / `0` 也能正常表达；
    - `one_of`：`state[key]` 命中取值集合；
    - `when`：命名判定函数（`PredicateRegistry`）返回真值时命中，不需要 `key`。
    """

    source: str
    target: str
    key: str = ""
    equals: Any = _UNSET
    one_of: tuple[Any, ...] = ()
    when: str | None = None

    @property
    def has_equals(self) -> bool:
        """是否给了 `equals`（而不是 `one_of` / `when`）。"""
        return self.equals is not _UNSET


@dataclass(frozen=True)
class DagNode:
    """DAG 里的一个节点：`type` 决定用哪个工厂，`params` 原样交给工厂。"""

    id: str
    type: str
    params: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class DagSpec:
    """一张 per-task DAG：入口、节点表、静态边与条件转移（必须无环）。

    - `nodes`：`id -> DagNode`（JSON 用列表表达，便于发现重复 id）；
    - `edges`：`(源, 目标)` 静态边，同一源至多一条（GraphSpec 是单后继语义）；
    - `transitions`：条件转移，同一 source 按声明顺序求值、首个命中生效；
    - `schema_version`：下游 DAG 方言的版本号，框架只拒绝「比框架新」的版本；
    - `metadata`：下游自由元数据（任意 JSON 结构），原样透传、往返不丢；
    - 无出边的终止节点在 `build_graph` 时自动补 `-> END`。

    构造请走 `from_dict`（含全部校验）；直接构造的实例在 `build_graph` 时同样被校验。
    """

    entry: str
    nodes: Mapping[str, DagNode]
    edges: tuple[tuple[str, str], ...] = ()
    transitions: tuple[DagTransition, ...] = ()
    schema_version: int = DAG_SCHEMA_VERSION
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DagSpec:
        """解析并校验 JSON 形状的 DAG 规格；任何违规都抛 `DagError`。

        未知顶层键直接拒绝（拼写错误如 `transiton` 不会被静默忽略，G13）。
        """
        if not isinstance(data, Mapping):
            raise DagError(f"DAG 规格必须是 JSON 对象，实际 {type(data).__name__}")
        unknown = sorted(set(data) - SPEC_KEYS)
        if unknown:
            raise DagError(f"DAG 规格含未知顶层键：{unknown}（合法键：{sorted(SPEC_KEYS)}）")

        version = _check_schema_version(data.get("schema_version", DAG_SCHEMA_VERSION))

        entry = data.get("entry")
        if not isinstance(entry, str) or not entry:
            raise DagError(f"entry 必须是非空字符串：{entry!r}")

        metadata = data.get("metadata", {})
        if not isinstance(metadata, Mapping):
            raise DagError(f"metadata 必须是对象（自由元数据 Mapping）：{metadata!r}")

        nodes = _parse_nodes(data.get("nodes", ()))
        edges = _parse_edges(data.get("edges", ()))
        transitions = _parse_transitions(data.get("transitions", ()))
        dag = cls(
            entry=entry,
            nodes=nodes,
            edges=edges,
            transitions=transitions,
            schema_version=version,
            metadata=dict(metadata),
        )
        _validate(dag)
        return dag

    def to_dict(self) -> dict[str, Any]:
        """序列化回 JSON 形状（与 `from_dict` 互逆，可存进 state 或写文件）。"""
        return {
            "schema_version": self.schema_version,
            "entry": self.entry,
            "nodes": [
                {"id": node.id, "type": node.type, "params": dict(node.params)}
                for node in self.nodes.values()
            ],
            "edges": [[source, target] for source, target in self.edges],
            "transitions": [_transition_to_dict(transition) for transition in self.transitions],
            "metadata": dict(self.metadata),
        }


# --- 解析 --------------------------------------------------------------------


def _check_schema_version(version: Any) -> int:
    """schema 版本口径（from_dict 与 build_graph 共用，两入口结果一致）。

    - 必须是整数（bool 不算）；
    - 只拒绝「比框架新」的版本（提示升级框架）；
    - 正整数下限：0 / 负版本无意义。
    """
    if isinstance(version, bool) or not isinstance(version, int):
        raise DagError(f"schema_version 必须是整数：{version!r}")
    if version > DAG_SCHEMA_VERSION:
        raise DagError(
            f"schema_version={version} 高于本框架支持的上限 {DAG_SCHEMA_VERSION}：请升级框架"
        )
    if version < 1:
        raise DagError(f"schema_version 非法：{version}（版本号从 1 开始）")
    return version


def _require_name(value: Any, what: str) -> str:
    """非空字符串字段的统一校验。"""
    if not isinstance(value, str) or not value:
        raise DagError(f"{what} 必须是非空字符串：{value!r}")
    return value


def _parse_nodes(raw: Any) -> dict[str, DagNode]:
    """解析 nodes 列表（拒绝 Mapping / 字符串：必须是可发现重复 id 的列表）。"""
    if isinstance(raw, (str, bytes, Mapping)) or not isinstance(raw, Sequence):
        raise DagError('nodes 必须是 [{"id", "type", "params"}] 列表（用列表以便发现重复 id）')
    nodes: dict[str, DagNode] = {}
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise DagError(f"nodes[{index}] 必须是对象：{item!r}")
        unknown = sorted(set(item) - {"id", "type", "params"})
        if unknown:
            raise DagError(f"nodes[{index}] 含未知键：{unknown}（合法键：id / type / params）")
        node_id = _require_name(item.get("id"), f"nodes[{index}].id")
        type_name = _require_name(item.get("type"), f"nodes[{index}].type（{node_id!r}）")
        if node_id == END:
            raise DagError(f"节点 id 不得使用保留哨兵 {END!r}")
        if node_id in nodes:
            raise DagError(f"重复节点 id：{node_id!r}")
        params = item.get("params", {})
        if not isinstance(params, Mapping):
            raise DagError(f"节点 {node_id!r} 的 params 必须是对象：{params!r}")
        nodes[node_id] = DagNode(id=node_id, type=type_name, params=dict(params))
    return nodes


def _parse_edges(raw: Any) -> tuple[tuple[str, str], ...]:
    """解析 edges：`[[源, 目标], ...]`（二元组）。"""
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise DagError(f"edges 必须是 [[源, 目标], ...] 列表：{raw!r}")
    edges: list[tuple[str, str]] = []
    for index, item in enumerate(raw):
        if isinstance(item, (str, bytes)) or not isinstance(item, Sequence) or len(item) != 2:
            raise DagError(f"edges[{index}] 必须是 [源, 目标] 二元组：{item!r}")
        source = _require_name(item[0], f"edges[{index}][0]")
        target = _require_name(item[1], f"edges[{index}][1]")
        edges.append((source, target))
    return tuple(edges)


def _parse_transitions(raw: Any) -> tuple[DagTransition, ...]:
    """解析 transitions：只做 JSON 形状与类型校验（互斥规则统一在 `_validate`）。

    - `when` 必须是字符串名字（`None` 会丢失「给了没有」的信息，故在解析期拒绝）；
    - `one_of` 必须是非空取值列表；
    - `key` 原样带上：`when` 转移不需要它、值匹配需要它，都由 `_validate` 判定。
    """
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise DagError(f"transitions 必须是对象列表：{raw!r}")
    transitions: list[DagTransition] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise DagError(f"transitions[{index}] 必须是对象：{item!r}")
        source = _require_name(item.get("source"), f"transitions[{index}].source")
        target = _require_name(item.get("target"), f"transitions[{index}].target")
        when = None
        if "when" in item:
            when = _require_name(item["when"], f"transitions[{index}].when")
        extras: dict[str, Any] = {}
        if "equals" in item:
            extras["equals"] = item["equals"]
        if "one_of" in item:
            values = item["one_of"]
            if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
                raise DagError(f"one_of 必须是取值列表：{source!r} -> {target!r}：{values!r}")
            if not values:
                raise DagError(f"one_of 不能为空（永远不命中）：{source!r} -> {target!r}")
            extras["one_of"] = tuple(values)
        transitions.append(
            DagTransition(
                source=source,
                target=target,
                key=item.get("key", ""),
                when=when,
                **extras,
            )
        )
    return tuple(transitions)


def _transition_to_dict(transition: DagTransition) -> dict[str, Any]:
    """单条条件转移 → JSON 形状（equals / one_of / when 恰好一个）。"""
    data: dict[str, Any] = {"source": transition.source, "target": transition.target}
    if transition.when is not None:
        if transition.has_equals or transition.one_of or transition.key:
            raise DagError(
                f"when 转移不得同时带 key / equals / one_of："
                f"{transition.source!r} -> {transition.target!r}"
            )
        data["when"] = transition.when
        return data
    if not transition.key:
        raise DagError(
            f"equals / one_of 转移缺少 key：{transition.source!r} -> {transition.target!r}"
        )
    data["key"] = transition.key
    if transition.has_equals:
        if transition.one_of:
            raise DagError(
                f"条件转移同时有 equals 与 one_of：{transition.source!r} -> {transition.target!r}"
            )
        data["equals"] = transition.equals
        return data
    if transition.one_of:
        data["one_of"] = list(transition.one_of)
        return data
    raise DagError(
        f"条件转移缺少 equals / one_of / when：{transition.source!r} -> {transition.target!r}"
    )


# --- 校验 --------------------------------------------------------------------


def _adjacency(dag: DagSpec) -> dict[str, list[str]]:
    """静态边 + 条件转移合在一起的邻接表（环 / 可达性都按全量边判）。"""
    adjacency: dict[str, list[str]] = {node_id: [] for node_id in dag.nodes}
    for source, target in dag.edges:
        adjacency.setdefault(source, []).append(target)
    for transition in dag.transitions:
        adjacency.setdefault(transition.source, []).append(transition.target)
    return adjacency


def _validate(dag: DagSpec) -> None:
    """语义校验（版本 + 规则 2-9）：from_dict 与 build_graph 共用同一口径。"""
    _check_schema_version(dag.schema_version)
    nodes = set(dag.nodes)
    if dag.entry not in nodes:
        raise DagError(f"entry 节点不存在：{dag.entry!r}，已声明节点 {sorted(nodes)}")

    static_sources: set[str] = set()
    seen_edges: set[tuple[str, str]] = set()
    for source, target in dag.edges:
        if source not in nodes:
            raise DagError(f"静态边源节点不存在：{source!r}")
        if target not in nodes:
            raise DagError(f"静态边指向未知节点：{source!r} -> {target!r}")
        if source == target:
            raise DagError(f"不允许自环：{source!r} -> {target!r}")
        if (source, target) in seen_edges:
            raise DagError(f"重复边：{source!r} -> {target!r}")
        seen_edges.add((source, target))
        if source in static_sources:
            raise DagError(f"同一节点只能有一条静态出边：{source!r}（GraphSpec 是单后继语义）")
        static_sources.add(source)

    transition_sources: set[str] = set()
    for transition in dag.transitions:
        if transition.source not in nodes:
            raise DagError(f"条件转移源节点不存在：{transition.source!r}")
        if transition.target not in nodes:
            raise DagError(f"条件转移指向未知节点：{transition.source!r} -> {transition.target!r}")
        matchers = (transition.has_equals, bool(transition.one_of), transition.when is not None)
        if sum(matchers) != 1:
            raise DagError(
                f"条件转移必须恰好给 equals / one_of / when 之一："
                f"{transition.source!r} -> {transition.target!r}"
            )
        if transition.when is not None:
            if not isinstance(transition.when, str) or not transition.when:
                raise DagError(f"条件转移 when 必须是非空字符串：{transition.when!r}")
            if transition.key:
                raise DagError(
                    f"when 转移不需要 key：{transition.source!r} -> {transition.target!r}"
                )
        elif not isinstance(transition.key, str) or not transition.key:
            raise DagError(f"条件转移 key 必须是非空字符串：{transition.key!r}")
        transition_sources.add(transition.source)

    both = sorted(static_sources & transition_sources)
    if both:
        raise DagError(f"同一节点不得同时有静态边与条件转移：{both}")

    _check_acyclic(dag)
    _check_reachable(dag)


def _check_acyclic(dag: DagSpec) -> None:
    """环检测（静态边 + 条件转移一起判）：迭代 DFS，报错带完整环路径。"""
    adjacency = _adjacency(dag)
    white, gray, black = 0, 1, 2
    color = {node_id: white for node_id in dag.nodes}
    for start in dag.nodes:
        if color[start] != white:
            continue
        color[start] = gray
        path = [start]
        stack: list[tuple[str, int]] = [(start, 0)]
        while stack:
            node, index = stack[-1]
            targets = adjacency[node]
            if index >= len(targets):
                color[node] = black
                stack.pop()
                path.pop()
                continue
            stack[-1] = (node, index + 1)
            nxt = targets[index]
            if color.get(nxt) == gray:
                cycle = path[path.index(nxt):] + [nxt]
                raise DagError("per-task DAG 必须无环：" + " -> ".join(cycle))
            if color.get(nxt) == white:
                color[nxt] = gray
                path.append(nxt)
                stack.append((nxt, 0))


def _check_reachable(dag: DagSpec) -> None:
    """从 entry 沿全量边不可达的节点：per-task DAG 不允许悬空节点。"""
    adjacency = _adjacency(dag)
    seen = {dag.entry}
    pending = [dag.entry]
    while pending:
        current = pending.pop()
        for nxt in adjacency.get(current, ()):
            if nxt not in seen:
                seen.add(nxt)
                pending.append(nxt)
    unreachable = sorted(set(dag.nodes) - seen)
    if unreachable:
        raise DagError(f"从 entry {dag.entry!r} 不可达的节点：{unreachable}")


def _dominators(dag: DagSpec) -> dict[str, set[str]]:
    """各节点的支配集合（走到该节点的所有路径都必经的节点，含自身）。

    标准迭代数据流：`dom(n) = {n} ∪ ⋂ dom(前驱)`，entry 只支配自己。
    图已由 `_validate` 保证无环且全部可达。
    """
    nodes = list(dag.nodes)
    predecessors: dict[str, set[str]] = {node_id: set() for node_id in nodes}
    for source, targets in _adjacency(dag).items():
        for target in targets:
            predecessors[target].add(source)

    dominators: dict[str, set[str]] = {node_id: set(nodes) for node_id in nodes}
    dominators[dag.entry] = {dag.entry}
    changed = True
    while changed:
        changed = False
        for node_id in nodes:
            if node_id == dag.entry:
                continue
            incoming = predecessors[node_id]
            if incoming:
                updated = set.intersection(*(dominators[pred] for pred in incoming)) | {node_id}
            else:
                updated = {node_id}
            if updated != dominators[node_id]:
                dominators[node_id] = updated
                changed = True
    return dominators


def _check_required(dag: DagSpec, required: Collection[str]) -> None:
    """required 门禁节点必须存在，且支配所有终止节点（否则下游可绕过门禁）。

    终止节点 = 没有出边的节点（`build_graph` 会给它们补 `-> END`）。
    节点存在即从 entry 可达（`_validate` 的可达性保证）。
    `required` 为空时直接返回：支配集合是 O(V²) 的，未声明门禁的 DAG 不必付这笔开销。
    """
    if not required:
        return
    missing = sorted(set(required) - set(dag.nodes))
    if missing:
        raise DagError(f"缺少下游声明的门禁节点：{missing}（项目 DAG 不得绕过门禁）")

    outgoing = {source for source, _ in dag.edges} | {t.source for t in dag.transitions}
    terminals = [node_id for node_id in dag.nodes if node_id not in outgoing]
    dominators = _dominators(dag)
    bypassed = [
        (gate, terminal)
        for gate in sorted(set(required))
        for terminal in terminals
        if gate not in dominators[terminal]
    ]
    if bypassed:
        details = "，".join(f"{gate!r} 不支配终止节点 {terminal!r}" for gate, terminal in bypassed)
        raise DagError(f"required 门禁节点必须支配所有终止节点（否则可绕过）：{details}")


# --- 构图 --------------------------------------------------------------------

#: 节点工厂：DAG 节点（含 params）→ 引擎可执行的 NodeFn。
NodeFactory = Callable[[DagNode], NodeFn]
#: 命名判定函数：读 state，返回真值表示转移命中。
PredicateFn = Callable[[Mapping[str, Any]], bool]


@dataclass(frozen=True)
class NodeRegistrySnapshot:
    """不可变节点注册表快照：与 `NodeRegistry` 同接口，供构图期一次性解析。

    - 构造时复制 `factories` 为 `MappingProxyType` 只读视图，之后原注册表变化不影响快照；
    - `resolve` 未知类型抛 `DagError`（与 `NodeRegistry.resolve` 同口径）；
    - `_missing_factories` 是可选的错误工厂表（插件停用后按类型名抛领域错误），
      不改变普通快照的 `types()` 结果。
    """

    _factories: Mapping[str, NodeFactory] = field(default_factory=dict)
    _missing_factories: Mapping[str, Callable[[], Exception]] = field(
        default_factory=dict, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "_factories", MappingProxyType(dict(self._factories)))
        object.__setattr__(self, "_missing_factories", MappingProxyType(dict(self._missing_factories)))

    def resolve(self, type_name: str) -> NodeFactory:
        """取工厂；未知类型先看禁用表（如有），否则抛 `DagError`。"""
        try:
            return self._factories[type_name]
        except KeyError:
            blocked = self._missing_factories.get(type_name)
            if blocked is not None:
                raise blocked()
            registered = list(self.types())
            raise DagError(f"未知节点类型：{type_name!r}，已注册类型 {registered}") from None

    def types(self) -> tuple[str, ...]:
        """快照内可用的类型名（排序）。"""
        return tuple(sorted(self._factories))


class NodeRegistry:
    """节点类型名 → 工厂的注册表；同一类型只允许注册一次（重复注册即报错）。"""

    def __init__(self) -> None:
        self._factories: dict[str, NodeFactory] = {}

    def register(self, type_name: str, factory: NodeFactory) -> None:
        """注册节点类型；类型名重复或工厂不可调用都抛 `DagError`。"""
        if not isinstance(type_name, str) or not type_name:
            raise DagError(f"节点类型名必须是非空字符串：{type_name!r}")
        if not callable(factory):
            raise DagError(f"节点工厂必须可调用：{factory!r}")
        if type_name in self._factories:
            raise DagError(f"节点类型已注册：{type_name!r}（检查是否重复注册）")
        self._factories[type_name] = factory

    def resolve(self, type_name: str) -> NodeFactory:
        """取工厂；未知类型抛 `DagError`（消息列出已注册类型）。"""
        try:
            return self._factories[type_name]
        except KeyError:
            registered = list(self.types())
            raise DagError(f"未知节点类型：{type_name!r}，已注册类型 {registered}") from None

    def types(self) -> tuple[str, ...]:
        """已注册类型名（排序）。"""
        return tuple(sorted(self._factories))

    def snapshot(self) -> NodeRegistrySnapshot:
        """返回当前注册表的不可变快照（复制工厂映射，之后注册不影响快照）。"""
        return NodeRegistrySnapshot(dict(self._factories))


class PredicateRegistry:
    """命名判定函数注册表：DAG JSON 只写名字（`{"when": "名字"}`），保持可序列化。

    与 `NodeRegistry` 同风格：名字唯一、重复注册报错、未知名字报错并列出已注册项。
    判定函数在构图期解析（缺 registry / 未注册名字都是 `DagError`，不是运行期错误）。
    """

    def __init__(self) -> None:
        self._predicates: dict[str, PredicateFn] = {}

    def register(self, name: str, fn: PredicateFn) -> None:
        """注册判定函数；名字重复或不可调用都抛 `DagError`。"""
        if not isinstance(name, str) or not name:
            raise DagError(f"判定函数名必须是非空字符串：{name!r}")
        if not callable(fn):
            raise DagError(f"判定函数必须可调用：{fn!r}")
        if name in self._predicates:
            raise DagError(f"判定函数已注册：{name!r}（检查是否重复注册）")
        self._predicates[name] = fn

    def resolve(self, name: str) -> PredicateFn:
        """取判定函数；未知名字抛 `DagError`（消息列出已注册名字）。"""
        try:
            return self._predicates[name]
        except KeyError:
            registered = list(self.names())
            raise DagError(f"未知判定函数：{name!r}，已注册 {registered}") from None

    def names(self) -> tuple[str, ...]:
        """已注册名字（排序）。"""
        return tuple(sorted(self._predicates))


def build_graph(
    dag: DagSpec,
    registry: NodeRegistry,
    *,
    required: Collection[str] = (),
    predicates: PredicateRegistry | None = None,
) -> GraphSpec:
    """把 DAG 规格编译成现有引擎可执行的 `GraphSpec`。

    - `required`：下游声明的门禁节点 id 必须存在，且**支配所有终止节点**
      （所有从 entry 到任一终止节点的路径都经过它），否则 `DagError`：
      下游不能被项目 DAG 绕过门禁；
    - `predicates`：`when` 转移的命名判定函数来源；转移用了 `when` 却没传
      registry、或名字未注册，都在**构图期**抛 `DagError`；
    - 节点函数由 `factory(node)` 生成，`params` 原样交给工厂；
    - 静态边原样搬运；同一 source 的条件转移合并成一个 `RouterFn`
      （按声明顺序求值，全部未命中抛 `DagRoutingError`）；
    - 无出边的终止节点自动补 `edges[node] = END`。
    """
    _validate(dag)
    _check_required(dag, required)

    when_names = sorted({t.when for t in dag.transitions if t.when is not None})
    if when_names and predicates is None:
        raise DagError(
            f"条件转移使用了 when {when_names}，但未传 predicates（构图期即失败）"
        )

    nodes: dict[str, NodeFn] = {}
    for node_id, node in dag.nodes.items():
        nodes[node_id] = registry.resolve(node.type)(node)

    edges: dict[str, str] = {source: target for source, target in dag.edges}

    by_source: dict[str, list[DagTransition]] = {}
    for transition in dag.transitions:
        by_source.setdefault(transition.source, []).append(transition)
    conditional_edges: dict[str, RouterFn] = {
        source: _make_router(source, tuple(items), predicates)
        for source, items in by_source.items()
    }

    outgoing = set(edges) | set(conditional_edges)
    for node_id in dag.nodes:
        if node_id not in outgoing:
            edges[node_id] = END

    return GraphSpec(
        entry=dag.entry,
        nodes=nodes,
        edges=edges,
        conditional_edges=conditional_edges,
    )


def _make_router(
    source: str,
    transitions: tuple[DagTransition, ...],
    predicates: PredicateRegistry | None,
) -> RouterFn:
    """把同一 source 的条件转移编译成一个路由闭包（首个命中生效）。

    `when` 在构图期解析成具体函数（未注册名字立刻报错），运行期只做判定。
    """
    compiled: list[tuple[DagTransition, PredicateFn | None]] = []
    for transition in transitions:
        predicate: PredicateFn | None = None
        if transition.when is not None:
            if predicates is None:
                raise DagError(f"when 转移缺少 PredicateRegistry：{source!r}")
            predicate = predicates.resolve(transition.when)
        compiled.append((transition, predicate))

    def route(state: Mapping[str, Any]) -> str:
        for transition, predicate in compiled:
            if predicate is not None:
                if predicate(state):
                    return transition.target
                continue
            if transition.key not in state:
                continue
            value = state[transition.key]
            if transition.has_equals:
                if value == transition.equals:
                    return transition.target
            elif value in transition.one_of:
                return transition.target
        raise DagRoutingError(
            f"条件转移无命中：{source!r}（{_describe_outcome(state, compiled)}）"
        )

    return route


def _describe_outcome(
    state: Mapping[str, Any],
    compiled: list[tuple[DagTransition, PredicateFn | None]],
) -> str:
    """错误消息里的「key=安全摘要 / when=名字」（缺失键显式标注）。

    不输出完整 state：容器只给类型与长度，标量脱敏并限长（`redact_secrets`）。
    """
    parts: list[str] = []
    seen: set[str] = set()
    for transition, _predicate in compiled:
        if transition.when is not None:
            label = f"when={transition.when!r}"
            if label not in seen:
                seen.add(label)
                parts.append(label)
            continue
        if transition.key in seen:
            continue
        seen.add(transition.key)
        if transition.key in state:
            parts.append(f"{transition.key}={_safe_value(state[transition.key])}")
        else:
            parts.append(f"{transition.key}=<缺失>")
    return "，".join(parts)


#: 路由失败摘要里单个标量值的字符上限（先脱敏再截断）。
_SAFE_VALUE_LIMIT = 160


def _safe_value(value: Any) -> str:
    """诊断用安全视图：容器只给类型与长度，标量先脱敏再限长。"""
    if isinstance(value, (Mapping, list, tuple, set, frozenset)):
        return f"<{type(value).__name__} len={len(value)}>"
    return redact_secrets(repr(value), limit=_SAFE_VALUE_LIMIT)


# --- state 持久化 -------------------------------------------------------------


def dag_to_state(dag: DagSpec) -> dict[str, Any]:
    """把 DAG 规格序列化进 state（`{DAG_STATE_KEY: dag.to_dict()}`）。"""
    return {DAG_STATE_KEY: dag.to_dict()}


def dag_from_state(state: Mapping[str, Any]) -> DagSpec:
    """从 state 读回 DAG 规格；缺 `state["dag"]` 或规格非法都抛 `DagError`。"""
    if DAG_STATE_KEY not in state:
        raise DagError(f"state 缺少 {DAG_STATE_KEY!r}：不是 DAG 会话")
    return DagSpec.from_dict(state[DAG_STATE_KEY])


__all__ = [
    "DAG_SCHEMA_VERSION",
    "DAG_STATE_KEY",
    "DagError",
    "DagNode",
    "DagRoutingError",
    "DagSpec",
    "DagTransition",
    "NodeFactory",
    "NodeRegistry",
    "NodeRegistrySnapshot",
    "PredicateFn",
    "PredicateRegistry",
    "build_graph",
    "dag_from_state",
    "dag_to_state",
]
