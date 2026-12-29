"""plugin 子命令：演示最小插件 + 热插拔 + 停用（全部在临时 home 内自包含）。

流程：写入单文件插件（节点类型 `demo_echo`，输出 `text + ":v1"`）→
`PluginManager(home).enable` → `compose_registry` → `build_graph` → `compile_graph`
→ `invoke` 得到 v1；改写插件为 v2，先验证 pinned 哈希门禁（`PluginIntegrityError`），
再用第二个 `PluginManager(home)` 只刷新磁盘 allowlist pinned 哈希（演示 manager 仍停在 v1，
新构图仍输出 v1），随后由演示 manager 自己调用 `reload()` 才切换到 v2 代际 —— 旧已编译图
仍输出 v1，新构图输出 v2；最后 `disable` —— 旧图仍可用，新构图 `resolve` 抛
`PluginDisabledError`（`DISABLED`）。
"""

from __future__ import annotations

import argparse
import json
import tempfile
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Any

from loop_graph_core.cli import emit_json
from loop_graph_core.graph import DagSpec, build_graph, compile_graph
from loop_graph_core.plugins import (
    LoadedPlugin,
    NodeRegistrySnapshot,
    PluginDisabledError,
    PluginError,
    PluginGeneration,
    PluginInfo,
    PluginIntegrityError,
    PluginLoader,
    PluginManager,
    PluginNotFoundError,
    PluginValidationError,
    default_loaders,
    detect_loader,
    detect_plugin_format,
    loader_for_format,
)
from loop_graph_core.plugins.declarative import DECLARATIVE_MAX_YAML_LINES
from loop_graph_core.plugins.manifest import (
    PinnedPlugin,
    check_expected_sha256,
    compute_plugin_sha256,
)

from ..common import SubParsers

#: 演示用插件名、节点类型与输入文本。
PLUGIN_NAME = "demo-echo"
NODE_TYPE = "demo_echo"
ENTRY_TEXT = "hi"

#: 单文件插件模板：`tag` 决定输出后缀（v1 / v2）。
_PLUGIN_TEMPLATE = """from loop_graph_core.plugins import Plugin, plugin_node


@plugin_node({node_type!r})
def build_demo_echo(node):
    def run(state):
        return {{{node_type!r}: state.get("text", "") + ":{tag}"}}

    return run


PLUGIN = Plugin(name={name!r}, version={version!r}, api_version="1")
"""


def _write_plugin(directory: Path, *, tag: str, version: str) -> None:
    """写入单文件插件 `plugin.py`。"""
    directory.mkdir(parents=True, exist_ok=True)
    source = _PLUGIN_TEMPLATE.format(
        node_type=NODE_TYPE, tag=tag, name=PLUGIN_NAME, version=version
    )
    (directory / "plugin.py").write_text(source, encoding="utf-8")


def _demo_dag() -> DagSpec:
    """只含一个插件节点类型的最小 DAG 规格。"""
    return DagSpec.from_dict(
        {
            "schema_version": 1,
            "entry": "n1",
            "nodes": [{"id": "n1", "type": NODE_TYPE}],
        }
    )


def _invoke_with_registry(manager: PluginManager) -> tuple[NodeRegistrySnapshot, str]:
    """快照构图 → 编译 → invoke，返回快照与节点输出。"""
    snapshot = manager.compose_registry()
    graph = build_graph(_demo_dag(), snapshot)
    compiled = compile_graph(graph, max_steps=10, engine="minigraph")
    state = compiled.invoke({"text": ENTRY_TEXT})
    return snapshot, str(state.get(NODE_TYPE, ""))


def _cmd_demo(args: argparse.Namespace) -> int:
    """跑完整插件生命周期演示：v1 → 漂移拒绝 → refresh/reload v2 → disable。"""
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if args.home is not None:
        home = Path(args.home)
    else:
        temp_dir = tempfile.TemporaryDirectory(prefix="full-demo-plugin-")
        home = Path(temp_dir.name)
    plugin_dir = home / "demo-echo-plugin"
    try:
        manager = PluginManager(home)
        _write_plugin(plugin_dir, tag="v1", version="0.1.0")
        manager.enable(PLUGIN_NAME, plugin_dir)

        # v1：构图并保留旧已编译图（old_graph），后续热插拔不得影响它。
        snapshot_v1 = manager.compose_registry()
        old_graph = compile_graph(
            build_graph(_demo_dag(), snapshot_v1), max_steps=10, engine="minigraph"
        )
        v1_output = str(old_graph.invoke({"text": ENTRY_TEXT}).get(NODE_TYPE, ""))
        if v1_output != f"{ENTRY_TEXT}:v1":
            raise RuntimeError(f"插件 v1 输出异常：{v1_output!r}")

        # 改写为 v2：allowlist pinned 哈希不一致，未 refresh 的 reload 必须被拒绝。
        _write_plugin(plugin_dir, tag="v2", version="0.2.0")
        integrity_code: str | None = None
        try:
            manager.reload(PLUGIN_NAME)
        except PluginIntegrityError as exc:
            integrity_code = exc.code
        if integrity_code != "INTEGRITY":
            raise RuntimeError(f"v2 改写后 reload 应被 pinned 哈希门禁拒绝，实际：{integrity_code!r}")

        # 用一个只写磁盘控制面的第二个 manager 刷新 allowlist pinned 哈希（等同 CLI
        # `reload --refresh`）；演示 manager 的活动代际仍是 v1，不会被这次刷新切走。
        disk = PluginManager(home)
        disk.enable(PLUGIN_NAME, plugin_dir, refresh=True)
        before_reload_output = _invoke_with_registry(manager)[1]
        if before_reload_output != f"{ENTRY_TEXT}:v1":
            raise RuntimeError(
                f"磁盘 refresh 后、reload 前新构图应仍输出 v1，实际：{before_reload_output!r}"
            )

        # 只有演示 manager 自己调用 reload() 才切换到 v2 代际。
        reload_status = manager.reload(PLUGIN_NAME)
        old_after_reload = str(old_graph.invoke({"text": ENTRY_TEXT}).get(NODE_TYPE, ""))
        after_reload_output = _invoke_with_registry(manager)[1]
        if old_after_reload != f"{ENTRY_TEXT}:v1" or after_reload_output != f"{ENTRY_TEXT}:v2":
            raise RuntimeError(
                f"热插拔读数异常：旧图={old_after_reload!r}，新图={after_reload_output!r}"
            )

        # 停用：旧图继续可用；新构图 resolve 抛 PluginDisabledError（DISABLED）。
        disabled_status = manager.disable(PLUGIN_NAME)
        old_after_disable = str(old_graph.invoke({"text": ENTRY_TEXT}).get(NODE_TYPE, ""))
        if old_after_disable != f"{ENTRY_TEXT}:v1":
            raise RuntimeError(f"停用后旧图应保留 v1 输出，实际：{old_after_disable!r}")
        disabled_error: dict[str, Any]
        try:
            manager.compose_registry().resolve(NODE_TYPE)
        except PluginDisabledError as exc:
            disabled_error = {
                "error_type": type(exc).__name__,
                "code": exc.code,
                "message": str(exc),
            }
        else:
            raise RuntimeError("停用后新构图 resolve 应抛出 PluginDisabledError")
        if disabled_error["code"] != "DISABLED":
            raise RuntimeError(f"停用错误码异常：{disabled_error}")

        emit_json(
            {
                "status": "ok",
                "home": str(home),
                "plugin": PLUGIN_NAME,
                "node_type": NODE_TYPE,
                "v1_output": v1_output,
                "before_reload_output": before_reload_output,
                "after_reload_output": after_reload_output,
                "v2_state_version": reload_status.state_version,
                "old_graph_preserved": {
                    "after_reload": old_after_reload,
                    "after_disable": old_after_disable,
                },
                "reload": {
                    "integrity_gate": {
                        "error_type": "PluginIntegrityError",
                        "code": integrity_code,
                    },
                    "state": reload_status.state,
                },
                "disabled": {
                    "status": disabled_status.state,
                    "new_compose_error_type": disabled_error["error_type"],
                    "new_compose_error_code": disabled_error["code"],
                },
            }
        )
        return 0
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


# --- 通用插件系统验收 demo（#79） -------------------------------------------

#: 通用 Python 插件模板（与旧 `_PLUGIN_TEMPLATE` 独立，避免牵连旧 demo 契约）。
_GENERIC_PY_TEMPLATE = """from loop_graph_core.plugins import Plugin, plugin_node


@plugin_node("generic_py_echo")
def build_generic_py_echo(node):
    def run(state):
        return {{"generic_py_echo": "py:" + state.get("text", "")}}

    return run


PLUGIN = Plugin(name="generic-py", version={version!r}, api_version="1")
"""

#: 声明式插件 manifest（覆盖 template / prompt / map / if 四种 kind）。
_DECL_MANIFEST = """name: generic-decl
version: 0.1.0
api_version: "1"
extension_points: [node_factory]
nodes:
  - name: decl_greeting
    kind: template
    template_file: templates/greet.md
    output: greeting
  - name: decl_prompt
    kind: prompt
    template: "prompt:{{greeting}}"
    output: prompt
    role: user
    messages_output: messages
  - name: decl_map
    kind: map
    mapping:
      echo_text: greeting
  - name: decl_verdict
    kind: if
    condition:
      op: "=="
      path: text
      value: hi
    output: verdict
    then: "yes"
    else: "no"
"""


def _expect(condition: bool, message: str) -> None:
    """读数校验：不满足契约直接 RuntimeError，让 CLI 以退出码 1 暴露。"""
    if not condition:
        raise RuntimeError(message)


def _write_python_plugin(directory: Path, *, version: str = "0.1.0") -> None:
    """写入通用 Python 插件 `plugin.py`（`generic_py_echo`，输出 `py:<text>`）。"""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.py").write_text(
        _GENERIC_PY_TEMPLATE.format(version=version), encoding="utf-8"
    )


def _write_greet_template(directory: Path, suffix: str) -> None:
    """写入声明式插件引用模板 `templates/greet.md`。"""
    templates = directory / "templates"
    templates.mkdir(parents=True, exist_ok=True)
    (templates / "greet.md").write_text(f"hello {{{{text}}}}{suffix}", encoding="utf-8")


def _write_declarative_plugin(directory: Path, *, greet_suffix: str = "") -> None:
    """写入声明式插件 `plugin.yaml` + `templates/greet.md`。"""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.yaml").write_text(_DECL_MANIFEST, encoding="utf-8")
    _write_greet_template(directory, greet_suffix)


def _write_widget_plugin(directory: Path, *, version: str, suffix: str) -> None:
    """写入自定义 loader 演示插件 `plugin.widget`（JSON）。"""
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "name": "generic-widget",
        "version": version,
        "node_type": "generic_widget_echo",
        "prefix": "widget",
        "suffix": suffix,
    }
    (directory / "plugin.widget").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def _read_allowlist_file(scenario_home: Path) -> dict[str, Any]:
    """直接读取场景 home 的 allowlist（`<home>/.loop-graph-core/plugins.json`）。"""
    path = scenario_home / ".loop-graph-core" / "plugins.json"
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _write_allowlist_file(scenario_home: Path, payload: Mapping[str, Any]) -> None:
    """整文件覆盖写回场景 allowlist。"""
    path = scenario_home / ".loop-graph-core" / "plugins.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _reset_scenario_home(scenario_home: Path) -> None:
    """重置场景 allowlist，保证显式 `--home` 重复执行幂等。"""
    scenario_home.mkdir(parents=True, exist_ok=True)
    _write_allowlist_file(scenario_home, {"version": 1, "enabled": {}})


def _single_node_dag(node_type: str) -> DagSpec:
    """只含一个插件节点的最小 DAG 规格。"""
    return DagSpec.from_dict(
        {
            "schema_version": 1,
            "entry": "n1",
            "nodes": [{"id": "n1", "type": node_type}],
        }
    )


def _decl_dag() -> DagSpec:
    """声明式插件四 kind 链式 DAG：greeting → prompt → map → if。"""
    return DagSpec.from_dict(
        {
            "schema_version": 1,
            "entry": "n1",
            "nodes": [
                {"id": "n1", "type": "decl_greeting"},
                {"id": "n2", "type": "decl_prompt"},
                {"id": "n3", "type": "decl_map"},
                {"id": "n4", "type": "decl_verdict"},
            ],
            "edges": [["n1", "n2"], ["n2", "n3"], ["n3", "n4"]],
        }
    )


def _invoke(manager: PluginManager, dag: DagSpec) -> Any:
    """快照构图 → 编译 minigraph；返回已编译图（调用方自行 `.invoke(state)`）。"""
    snapshot = manager.compose_registry()
    graph = build_graph(dag, snapshot)
    return compile_graph(graph, max_steps=10, engine="minigraph")


def _capture_error(fn: Callable[[], object]) -> dict[str, str]:
    """执行并捕获 `PluginError`，返回 `{error_type, code}`；未抛异常即失败。"""
    try:
        fn()
    except PluginError as exc:
        return {"error_type": type(exc).__name__, "code": exc.code}
    raise RuntimeError("期望抛出 PluginError，但调用未报错")


class _WidgetPluginLoader:
    """演示用最小自定义 `PluginLoader`：加载 `plugin.widget`（JSON，不执行代码）。"""

    def __init__(self, format_id: str = "widget") -> None:
        self.format_id = format_id

    def can_load(self, path: str | Path) -> bool:
        try:
            root = Path(path)
            return root.is_dir() and (root / "plugin.widget").is_file()
        except (OSError, TypeError, ValueError):
            return False

    def read_pinned(self, path: str | Path) -> PinnedPlugin:
        try:
            target = Path(path)
        except (TypeError, ValueError) as exc:
            raise PluginValidationError(f"widget 插件路径非法：{path!r}（{exc}）") from exc
        root = target.parent if target.is_file() and target.name == "plugin.widget" else target
        if not root.is_dir() or not (root / "plugin.widget").is_file():
            raise PluginNotFoundError(f"widget 插件入口不存在：{target}")
        root = root.resolve()
        data = (root / "plugin.widget").read_bytes()
        sha256 = compute_plugin_sha256({"plugin.widget": data})
        return PinnedPlugin(
            root=root,
            entry_bytes=data,
            manifest_bytes=None,
            sha256=sha256,
            format=self.format_id,
            files=MappingProxyType({"plugin.widget": data}),
            entry_file="plugin.widget",
        )

    def read_pinned_parsed(self, path: str | Path) -> PinnedPlugin:
        return self.read_pinned(path)

    def _parse_widget(self, raw: PinnedPlugin) -> tuple[str, str, str, str, str]:
        try:
            data = json.loads(raw.entry_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PluginValidationError(f"plugin.widget 不是合法 JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise PluginValidationError("plugin.widget 顶层必须是对象")
        name = data.get("name")
        version = data.get("version")
        node_type = data.get("node_type")
        prefix = data.get("prefix")
        suffix = data.get("suffix", "")
        for field, value in (
            ("name", name),
            ("version", version),
            ("node_type", node_type),
            ("prefix", prefix),
        ):
            if not isinstance(value, str) or not value:
                raise PluginValidationError(
                    f"plugin.widget 的 {field} 必须是非空字符串：{value!r}"
                )
        if not isinstance(suffix, str):
            raise PluginValidationError(f"plugin.widget 的 suffix 必须是字符串：{suffix!r}")
        return name, version, node_type, prefix, suffix

    def inspect(
        self, target: PinnedPlugin | str | Path, pinned: PinnedPlugin | None = None
    ) -> PluginInfo:
        if isinstance(target, PinnedPlugin):
            raw = target if pinned is None else pinned
        elif pinned is not None:
            raw = pinned
        else:
            raw = self.read_pinned(target)
        if raw.format != self.format_id:
            raise PluginValidationError(
                f"{self.format_id} loader 无法解析格式为 {raw.format!r} 的 pinned 字节"
            )
        name, version, node_type, _prefix, _suffix = self._parse_widget(raw)
        return PluginInfo(
            name=name,
            version=version,
            api_version="1",
            entry="plugin.widget",
            extension_points=("node_factory",),
            node_names=(node_type,),
            permissions=(),
            dynamic_validated=True,
            format=self.format_id,
        )

    def load(
        self,
        pinned: PinnedPlugin,
        *,
        expected_name: str | None = None,
        expected_sha: str | None = None,
    ) -> LoadedPlugin:
        if pinned.format != self.format_id:
            raise PluginValidationError(
                f"{self.format_id} loader 无法加载格式为 {pinned.format!r} 的 pinned 字节"
            )
        check_expected_sha256(pinned.sha256, expected_sha)
        name, version, node_type, prefix, suffix = self._parse_widget(pinned)
        if expected_name is not None and name != expected_name:
            raise PluginValidationError(
                f"插件声明 name={name!r} 与期望名字 {expected_name!r} 不一致"
            )

        def factory(_dag_node: Any) -> Callable[[Mapping[str, Any]], dict[str, Any]]:
            def run(state: Mapping[str, Any]) -> dict[str, Any]:
                return {node_type: f"{prefix}:{state.get('text', '')}{suffix}"}

            return run

        module = ModuleType(f"loop_graph_widget_{name}")
        module.__file__ = str(pinned.root / "plugin.widget")
        module.__package__ = ""
        generation = PluginGeneration(
            version=version,
            sha256=pinned.sha256,
            module=module,
            factories=MappingProxyType({node_type: factory}),
            loaded_at=datetime.now(timezone.utc).isoformat(),
        )
        return LoadedPlugin(
            info=self.inspect(pinned),
            generation=generation,
            root=pinned.root,
            sha256=pinned.sha256,
            version=version,
            node_names=(node_type,),
            format=self.format_id,
        )


def _cmd_generic_demo(args: argparse.Namespace) -> int:
    """通用插件系统验收：loader 注册表 / 双格式构图 / allowlist / 安全门禁 / 自定义 loader。"""
    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if args.home is not None:
        home = Path(args.home)
    else:
        temp_dir = tempfile.TemporaryDirectory(prefix="full-demo-plugin-generic-")
        home = Path(temp_dir.name)
    try:
        scenarios = home / "generic-demo"

        # --- S1 loaders：格式检测与 loader 选择（验收 a + 多入口冲突） ---
        loaders_home = scenarios / "loaders"
        loaders_home.mkdir(parents=True, exist_ok=True)
        py_dir = loaders_home / "py-dir"
        decl_dir = loaders_home / "decl-dir"
        unmarked_dir = loaders_home / "unmarked-dir"
        widget_dir = loaders_home / "widget-dir"
        mixed_dir = loaders_home / "mixed-dir"
        _write_python_plugin(py_dir)
        _write_declarative_plugin(decl_dir)
        unmarked_dir.mkdir(parents=True, exist_ok=True)
        (unmarked_dir / "README.txt").write_text("no plugin marker\n", encoding="utf-8")
        _write_widget_plugin(widget_dir, version="0.1.0", suffix="")
        _write_python_plugin(mixed_dir)
        _write_declarative_plugin(mixed_dir)

        default_format_ids = [loader.format_id for loader in default_loaders()]
        _expect(
            default_format_ids == ["python", "declarative"],
            f"default_loaders 顺序异常：{default_format_ids!r}",
        )
        detect_formats = {
            "python_dir": detect_plugin_format(py_dir),
            "declarative_dir": detect_plugin_format(decl_dir),
            "unmarked_dir": detect_plugin_format(unmarked_dir),
        }
        _expect(
            detect_formats
            == {
                "python_dir": "python",
                "declarative_dir": "declarative",
                "unmarked_dir": "python",
            },
            f"detect_plugin_format 读数异常：{detect_formats!r}",
        )
        loader_formats = {
            "python": loader_for_format("python").format_id,
            "declarative": loader_for_format("declarative").format_id,
        }
        _expect(
            loader_formats == {"python": "python", "declarative": "declarative"},
            f"loader_for_format 读数异常：{loader_formats!r}",
        )
        expected_validation = {"error_type": "PluginValidationError", "code": "VALIDATION"}
        unknown_format = _capture_error(lambda: loader_for_format("bogus"))
        _expect(
            unknown_format == expected_validation,
            f"未知格式错误读数异常：{unknown_format!r}",
        )
        registry_loaders: list[PluginLoader] = [*default_loaders(), _WidgetPluginLoader()]
        detect_loaders = {
            "python_dir": detect_loader(py_dir).format_id,
            "declarative_dir": detect_loader(decl_dir).format_id,
            "widget_dir": detect_loader(widget_dir, loaders=registry_loaders).format_id,
        }
        _expect(
            detect_loaders
            == {"python_dir": "python", "declarative_dir": "declarative", "widget_dir": "widget"},
            f"detect_loader 读数异常：{detect_loaders!r}",
        )
        conflict_builtin = _capture_error(lambda: detect_loader(mixed_dir))
        conflict_custom = _capture_error(
            lambda: detect_loader(mixed_dir, loaders=registry_loaders)
        )
        _expect(
            conflict_builtin == conflict_custom == expected_validation,
            f"多入口冲突读数异常：builtin={conflict_builtin!r} custom={conflict_custom!r}",
        )

        # --- S2 main：Python + 声明式同级构图（b）与声明式热插拔（d） ---
        main_home = scenarios / "main"
        _reset_scenario_home(main_home)
        main_py_dir = main_home / "py-plugin"
        main_decl_dir = main_home / "decl-plugin"
        _write_python_plugin(main_py_dir)
        _write_declarative_plugin(main_decl_dir)
        main_manager = PluginManager(main_home)

        py_info = main_manager.inspect_path(main_py_dir)
        py_status = main_manager.enable("generic-py", main_py_dir)
        py_output = str(
            _invoke(main_manager, _single_node_dag("generic_py_echo"))
            .invoke({"text": "hi"})
            .get("generic_py_echo", "")
        )
        _expect(py_info.name == "generic-py", f"Python 插件名异常：{py_info.name!r}")
        _expect(py_info.format == "python", f"Python 插件 format 异常：{py_info.format!r}")
        _expect(py_status.state == "enabled", f"Python 插件 enable 状态异常：{py_status.state!r}")
        _expect(py_output == "py:hi", f"Python 插件输出异常：{py_output!r}")

        decl_info = main_manager.inspect_path(main_decl_dir)
        _expect(decl_info.name == "generic-decl", f"声明式插件名异常：{decl_info.name!r}")
        _expect(decl_info.format == "declarative", f"声明式插件 format 异常：{decl_info.format!r}")
        _expect(decl_info.entry == "plugin.yaml", f"声明式插件 entry 异常：{decl_info.entry!r}")
        decl_node_types = list(decl_info.node_names)
        _expect(
            decl_node_types == ["decl_greeting", "decl_map", "decl_prompt", "decl_verdict"],
            f"声明式插件 node_names 异常：{decl_node_types!r}",
        )
        decl_status = main_manager.enable("generic-decl", main_decl_dir)
        _expect(decl_status.state == "enabled", f"声明式插件 enable 状态异常：{decl_status.state!r}")
        old_decl_graph = _invoke(main_manager, _decl_dag())
        decl_v1_state = old_decl_graph.invoke({"text": "hi"})
        decl_outputs = {
            "greeting": decl_v1_state.get("greeting"),
            "prompt": decl_v1_state.get("prompt"),
            "messages": decl_v1_state.get("messages"),
            "echo_text": decl_v1_state.get("echo_text"),
            "verdict": decl_v1_state.get("verdict"),
        }
        _expect(
            decl_outputs
            == {
                "greeting": "hello hi",
                "prompt": "prompt:hello hi",
                "messages": [{"role": "user", "content": "prompt:hello hi"}],
                "echo_text": "hello hi",
                "verdict": "yes",
            },
            f"声明式 v1 输出异常：{decl_outputs!r}",
        )

        # 模板漂移（只改模板文件）→ reload 被 pinned 哈希拒绝。
        _write_greet_template(main_decl_dir, " v2")
        integrity_gate = _capture_error(lambda: main_manager.reload("generic-decl"))
        _expect(
            integrity_gate == {"error_type": "PluginIntegrityError", "code": "INTEGRITY"},
            f"声明式漂移门禁读数异常：{integrity_gate!r}",
        )
        disk_manager = PluginManager(main_home)
        disk_manager.enable("generic-decl", main_decl_dir, refresh=True)
        before_reload_output = str(
            _invoke(main_manager, _decl_dag()).invoke({"text": "hi"}).get("greeting", "")
        )
        _expect(
            before_reload_output == "hello hi",
            f"refresh 后 reload 前构图应仍输出 v1：{before_reload_output!r}",
        )
        reload_status = main_manager.reload("generic-decl")
        _expect(reload_status.state == "enabled", f"声明式 reload 状态异常：{reload_status.state!r}")
        after_reload_output = str(
            _invoke(main_manager, _decl_dag()).invoke({"text": "hi"}).get("greeting", "")
        )
        _expect(
            after_reload_output == "hello hi v2",
            f"声明式 reload 后输出异常：{after_reload_output!r}",
        )
        old_decl_after_reload = str(
            old_decl_graph.invoke({"text": "hi"}).get("greeting", "")
        )
        _expect(
            old_decl_after_reload == "hello hi",
            f"声明式旧编译图未保留 v1：{old_decl_after_reload!r}",
        )

        # --- S3 legacy：allowlist 旧格式（无 format）经 sync_from_disk 加载 ---
        legacy_home = scenarios / "legacy"
        _reset_scenario_home(legacy_home)
        legacy_py_dir = legacy_home / "py-plugin"
        _write_python_plugin(legacy_py_dir)
        legacy_m1 = PluginManager(legacy_home)
        legacy_m1.enable("generic-py", legacy_py_dir)
        legacy_allowlist = _read_allowlist_file(legacy_home)
        legacy_entry = legacy_allowlist["enabled"]["generic-py"]
        _expect(
            legacy_entry.get("format") == "python",
            f"enable 后 allowlist 条目应带 format=python：{legacy_entry!r}",
        )
        del legacy_entry["format"]
        allowlist_entry_had_format = "format" in legacy_entry
        _expect(
            allowlist_entry_had_format is False,
            "改写后的旧 allowlist 条目不应含 format 键",
        )
        _write_allowlist_file(legacy_home, legacy_allowlist)
        legacy_m2 = PluginManager(legacy_home)
        legacy_result = legacy_m2.sync_from_disk()
        legacy_applied = list(legacy_result.applied)
        legacy_skipped = list(legacy_result.skipped)
        legacy_failures = [failure.code for failure in legacy_result.failures]
        _expect(legacy_applied == ["generic-py"], f"legacy sync applied 异常：{legacy_applied!r}")
        _expect(legacy_skipped == [], f"legacy sync skipped 异常：{legacy_skipped!r}")
        _expect(legacy_failures == [], f"legacy sync failures 异常：{legacy_failures!r}")
        legacy_output = str(
            _invoke(legacy_m2, _single_node_dag("generic_py_echo"))
            .invoke({"text": "hi"})
            .get("generic_py_echo", "")
        )
        _expect(legacy_output == "py:hi", f"legacy sync 后输出异常：{legacy_output!r}")

        # --- S4 format-mismatch：显式 format 与实际不一致 → VALIDATION ---
        mismatch_home = scenarios / "format-mismatch"
        _reset_scenario_home(mismatch_home)
        mismatch_py_dir = mismatch_home / "py-plugin"
        _write_python_plugin(mismatch_py_dir)
        mismatch_m1 = PluginManager(mismatch_home)
        mismatch_m1.enable("generic-py", mismatch_py_dir)
        mismatch_allowlist = _read_allowlist_file(mismatch_home)
        mismatch_allowlist["enabled"]["generic-py"]["format"] = "declarative"
        _write_allowlist_file(mismatch_home, mismatch_allowlist)
        mismatch_m2 = PluginManager(mismatch_home)
        explicit_format_mismatch = _capture_error(
            lambda: mismatch_m2.enable("generic-py", mismatch_py_dir)
        )
        _expect(
            explicit_format_mismatch == expected_validation,
            f"显式 format 不一致读数异常：{explicit_format_mismatch!r}",
        )

        # --- S5 security：声明式安全门禁（重复 key / 路径逃逸 / 资源上限） ---
        security_home = scenarios / "security"
        _reset_scenario_home(security_home)
        security_manager = PluginManager(security_home)

        dup_key_dir = security_home / "dup-key"
        dup_key_dir.mkdir(parents=True, exist_ok=True)
        dup_manifest = _DECL_MANIFEST.replace(
            "name: generic-decl\n",
            "name: generic-decl\nname: generic-decl-dup\n",
            1,
        )
        (dup_key_dir / "plugin.yaml").write_text(dup_manifest, encoding="utf-8")

        escape_dir = security_home / "template-escape"
        escape_dir.mkdir(parents=True, exist_ok=True)
        escape_manifest = """name: generic-escape
version: 0.1.0
api_version: "1"
nodes:
  - name: escape_text
    kind: template
    template_file: "../escape.md"
    output: text
"""
        (escape_dir / "plugin.yaml").write_text(escape_manifest, encoding="utf-8")

        limit_dir = security_home / "resource-limit"
        limit_dir.mkdir(parents=True, exist_ok=True)
        padded_manifest = _DECL_MANIFEST + ("# pad\n" * (DECLARATIVE_MAX_YAML_LINES + 1))
        (limit_dir / "plugin.yaml").write_text(padded_manifest, encoding="utf-8")

        duplicate_key = _capture_error(lambda: security_manager.inspect_path(dup_key_dir))
        _expect(
            duplicate_key == expected_validation,
            f"重复 key 门禁读数异常：{duplicate_key!r}",
        )
        template_file_escape = _capture_error(
            lambda: security_manager.inspect_path(escape_dir)
        )
        _expect(
            template_file_escape
            == {"error_type": "PluginPathError", "code": "PATH_ESCAPE"},
            f"template_file 路径逃逸读数异常：{template_file_escape!r}",
        )
        resource_limit_error = _capture_error(
            lambda: security_manager.inspect_path(limit_dir)
        )
        _expect(
            resource_limit_error == expected_validation,
            f"资源上限门禁读数异常：{resource_limit_error!r}",
        )
        resource_limit = {
            "error_type": resource_limit_error["error_type"],
            "code": resource_limit_error["code"],
            "limit": "DECLARATIVE_MAX_YAML_LINES",
        }

        # --- S6 custom：自定义 loader 与内置 loader 共存 ---
        custom_home = scenarios / "custom"
        _reset_scenario_home(custom_home)
        custom_widget_dir = custom_home / "widget-dir"
        custom_py_dir = custom_home / "py-plugin"
        custom_ambiguous_dir = custom_home / "ambiguous-dir"
        custom_mixed_dir = custom_home / "mixed-builtin-dir"
        _write_widget_plugin(custom_widget_dir, version="0.1.0", suffix="")
        _write_python_plugin(custom_py_dir)
        _write_widget_plugin(custom_ambiguous_dir, version="0.1.0", suffix="")
        _write_python_plugin(custom_mixed_dir)
        _write_widget_plugin(custom_mixed_dir, version="0.1.0", suffix="")

        widget_loader = _WidgetPluginLoader()
        _expect(
            isinstance(widget_loader, PluginLoader),
            "自定义 loader 必须满足 PluginLoader 协议",
        )
        custom_loaders: list[PluginLoader] = [*default_loaders(), widget_loader]
        custom_manager = PluginManager(custom_home, loaders=custom_loaders)
        detect_loader_selected = detect_loader(
            custom_widget_dir, loaders=custom_loaders
        ).format_id
        _expect(
            detect_loader_selected == "widget",
            f"自定义 loader 未被 detect_loader 选中：{detect_loader_selected!r}",
        )
        widget_info = custom_manager.inspect_path(custom_widget_dir)
        widget_inspect = {
            "name": widget_info.name,
            "format": widget_info.format,
            "node_names": list(widget_info.node_names),
            "dynamic_validated": widget_info.dynamic_validated,
        }
        _expect(
            widget_inspect
            == {
                "name": "generic-widget",
                "format": "widget",
                "node_names": ["generic_widget_echo"],
                "dynamic_validated": True,
            },
            f"自定义 loader inspect 读数异常：{widget_inspect!r}",
        )
        widget_status = custom_manager.enable("generic-widget", custom_widget_dir)
        _expect(widget_status.state == "enabled", f"widget enable 状态异常：{widget_status.state!r}")
        old_widget_graph = _invoke(custom_manager, _single_node_dag("generic_widget_echo"))
        widget_output = str(
            old_widget_graph.invoke({"text": "hi"}).get("generic_widget_echo", "")
        )
        _expect(widget_output == "widget:hi", f"widget 输出异常：{widget_output!r}")

        # 与内置 loader 共存：同一个自定义 registry 里还能加载 Python 插件。
        custom_py_info = custom_manager.inspect_path(custom_py_dir)
        _expect(
            custom_py_info.format == "python",
            f"共存场景 Python inspect format 异常：{custom_py_info.format!r}",
        )
        custom_py_status = custom_manager.enable("generic-py", custom_py_dir)
        _expect(
            custom_py_status.state == "enabled",
            f"共存场景 Python enable 状态异常：{custom_py_status.state!r}",
        )
        custom_py_output = str(
            _invoke(custom_manager, _single_node_dag("generic_py_echo"))
            .invoke({"text": "hi"})
            .get("generic_py_echo", "")
        )
        _expect(custom_py_output == "py:hi", f"共存场景 Python 输出异常：{custom_py_output!r}")

        _write_widget_plugin(custom_widget_dir, version="0.2.0", suffix=" v2")
        widget_integrity_gate = _capture_error(
            lambda: custom_manager.reload("generic-widget")
        )
        _expect(
            widget_integrity_gate == {"error_type": "PluginIntegrityError", "code": "INTEGRITY"},
            f"widget 漂移门禁读数异常：{widget_integrity_gate!r}",
        )
        widget_disk = PluginManager(custom_home, loaders=custom_loaders)
        widget_disk.enable("generic-widget", custom_widget_dir, refresh=True)
        widget_before_reload = str(
            _invoke(custom_manager, _single_node_dag("generic_widget_echo"))
            .invoke({"text": "hi"})
            .get("generic_widget_echo", "")
        )
        _expect(
            widget_before_reload == "widget:hi",
            f"widget refresh 后 reload 前应仍输出 v1：{widget_before_reload!r}",
        )
        widget_reload_status = custom_manager.reload("generic-widget")
        _expect(
            widget_reload_status.state == "enabled",
            f"widget reload 状态异常：{widget_reload_status.state!r}",
        )
        widget_after_reload = str(
            _invoke(custom_manager, _single_node_dag("generic_widget_echo"))
            .invoke({"text": "hi"})
            .get("generic_widget_echo", "")
        )
        _expect(
            widget_after_reload == "widget:hi v2",
            f"widget reload 后输出异常：{widget_after_reload!r}",
        )
        widget_old_after_reload = str(
            old_widget_graph.invoke({"text": "hi"}).get("generic_widget_echo", "")
        )
        _expect(
            widget_old_after_reload == "widget:hi",
            f"widget 旧编译图未保留 v1：{widget_old_after_reload!r}",
        )

        ambiguity_loaders: list[PluginLoader] = [
            *default_loaders(),
            _WidgetPluginLoader(),
            _WidgetPluginLoader("widget-alt"),
        ]
        ambiguity = _capture_error(
            lambda: detect_loader(custom_ambiguous_dir, loaders=ambiguity_loaders)
        )
        _expect(
            ambiguity == expected_validation,
            f"多自定义 loader 歧义读数异常：{ambiguity!r}",
        )
        mixed_builtin_entry = detect_loader(
            custom_mixed_dir, loaders=custom_loaders
        ).format_id
        _expect(
            mixed_builtin_entry == "python",
            f"混合内置入口目录应优先 python：{mixed_builtin_entry!r}",
        )

        emit_json(
            {
                "status": "ok",
                "home": str(home),
                "loaders": {
                    "default_format_ids": default_format_ids,
                    "detect_plugin_format": detect_formats,
                    "loader_for_format": loader_formats,
                    "unknown_format": unknown_format,
                    "detect_loader": detect_loaders,
                    "multi_entry_conflict": conflict_builtin,
                },
                "python_plugin": {
                    "name": py_info.name,
                    "format": py_info.format,
                    "node_type": "generic_py_echo",
                    "state": py_status.state,
                    "output": py_output,
                },
                "declarative_plugin": {
                    "name": decl_info.name,
                    "format": decl_info.format,
                    "entry": decl_info.entry,
                    "kinds": ["template", "prompt", "map", "if"],
                    "node_types": decl_node_types,
                    "outputs": decl_outputs,
                },
                "allowlist": {
                    "legacy_no_format": {
                        "allowlist_entry_had_format": allowlist_entry_had_format,
                        "applied": legacy_applied,
                        "skipped": legacy_skipped,
                        "failures": legacy_failures,
                        "output": legacy_output,
                    },
                    "explicit_format_mismatch": explicit_format_mismatch,
                },
                "declarative_hot_swap": {
                    "integrity_gate": integrity_gate,
                    "after_refresh_before_reload_output": before_reload_output,
                    "after_reload_output": after_reload_output,
                    "old_graph_preserved": {"after_reload": old_decl_after_reload},
                },
                "declarative_security": {
                    "duplicate_key": duplicate_key,
                    "template_file_escape": template_file_escape,
                    "resource_limit": resource_limit,
                },
                "custom_loader": {
                    "format_id": widget_loader.format_id,
                    "detect_loader_selected": detect_loader_selected,
                    "inspect": widget_inspect,
                    "enable_state": widget_status.state,
                    "output": widget_output,
                    "integrity_gate": widget_integrity_gate,
                    "after_refresh_before_reload_output": widget_before_reload,
                    "after_reload_output": widget_after_reload,
                    "old_graph_preserved": {"after_reload": widget_old_after_reload},
                    "coexists_builtin_python": {
                        "inspect_format": custom_py_info.format,
                        "output": custom_py_output,
                    },
                    "ambiguity": ambiguity,
                    "mixed_builtin_entry": mixed_builtin_entry,
                },
            }
        )
        return 0
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


def register(subparsers: SubParsers) -> None:
    """注册插件热插拔演示。"""
    group = subparsers.add_parser("plugin", help="插件系统：最小插件 + 热插拔 + 停用")
    sub = group.add_subparsers(dest="plugin_command", required=True)
    demo = sub.add_parser("demo", help="最小插件 v1 → 热插拔 v2 → 停用（临时 home 自包含）")
    demo.set_defaults(func=_cmd_demo)
    generic = sub.add_parser(
        "generic-demo",
        help="通用插件系统验收：loader 注册表 + 声明式 + allowlist + 安全门禁 + 自定义 loader（临时 home 自包含）",
    )
    generic.set_defaults(func=_cmd_generic_demo)
