"""图子包：规格（spec）、通用 state、引擎解析与执行器、per-task DAG。"""

from __future__ import annotations

from .compiled import CompiledGraph
from .dag import (
    DAG_SCHEMA_VERSION,
    DAG_STATE_KEY,
    DagError,
    DagNode,
    DagRoutingError,
    DagSpec,
    DagTransition,
    NodeFactory,
    NodeRegistry,
    NodeRegistrySnapshot,
    PredicateRegistry,
    build_graph,
    dag_from_state,
    dag_to_state,
)
from .engine import ENGINE_ENV, ENGINES, compile_graph, resolve_engine
from .langgraph_engine import HAS_LANGGRAPH
from .minigraph_engine import RecursionLimitError, run_graph
from .spec import END, GraphSpec, GraphSpecError, longest_path, recursion_limit
from .state import (
    ReducerFn,
    StateValidationError,
    extract_reducers,
    merge_state,
    schema_keys,
    validate_state,
)

__all__ = [
    "DAG_SCHEMA_VERSION",
    "DAG_STATE_KEY",
    "END",
    "ENGINES",
    "ENGINE_ENV",
    "HAS_LANGGRAPH",
    "CompiledGraph",
    "DagError",
    "DagNode",
    "DagRoutingError",
    "DagSpec",
    "DagTransition",
    "GraphSpec",
    "GraphSpecError",
    "NodeFactory",
    "NodeRegistry",
    "NodeRegistrySnapshot",
    "PredicateRegistry",
    "RecursionLimitError",
    "ReducerFn",
    "StateValidationError",
    "build_graph",
    "compile_graph",
    "dag_from_state",
    "dag_to_state",
    "extract_reducers",
    "longest_path",
    "merge_state",
    "recursion_limit",
    "resolve_engine",
    "run_graph",
    "schema_keys",
    "validate_state",
]
