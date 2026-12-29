"""声明式节点插件（#76）：YAML / JSON manifest + 可选 Markdown 模板。

安全边界：

- 只解析受控数据契约（`plugin.yaml` / `plugin.json`）与同包内被声明的模板文件，
  绝不执行任意 Python 代码、不做动态 import、不做表达式 eval；
- 模板占位符只允许安全状态路径 `{{key}}` / `{{a.b}}`，条件只允许白名单操作符
  `==` / `!=` / `in` / `exists` / `and` / `or` / `not`；
- 路径、符号链接、TOCTOU 与内容哈希沿用 Python 插件的同一套纪律（ADR 21 §5.3）：
  哈希覆盖 manifest 与全部被引用的模板文件原始字节。
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..graph.dag import DagNode, NodeFactory
from ..graph.spec import NodeFn
from .errors import (
    PluginError,
    PluginIntegrityError,
    PluginNotFoundError,
    PluginPathError,
    PluginValidationError,
    resolve_error_code,
)
from .manifest import (
    DECLARATIVE_MANIFEST_FILES,
    DECLARATIVE_MANIFEST_JSON,
    DECLARATIVE_MANIFEST_YAML,
    SUPPORTED_API_VERSION,
    SUPPORTED_EXTENSION_POINTS,
    PinnedPlugin,
    _assert_no_symlink_chain,
    _is_link,
    _unique_entry_marker,
    _validate_relative_entry,
    compute_plugin_sha256,
)

#: 允许的节点 kind 白名单。
DECLARATIVE_NODE_KINDS: tuple[str, ...] = ("template", "prompt", "map", "if")

#: 声明式资源上限（模块级常量，便于测试引用；超限统一 `VALIDATION`）。
DECLARATIVE_MAX_MANIFEST_BYTES = 256 * 1024  # 256 KiB
DECLARATIVE_MAX_TEMPLATE_BYTES = 1024 * 1024  # 1 MiB
DECLARATIVE_MAX_PACKAGE_BYTES = 8 * 1024 * 1024  # 8 MiB
DECLARATIVE_MAX_REFERENCED_FILES = 64
DECLARATIVE_MAX_NODES = 256
DECLARATIVE_MAX_NESTING_DEPTH = 32
DECLARATIVE_MAX_YAML_LINES = 4096

_MANIFEST_KEYS = frozenset(
    {"name", "version", "api_version", "extension_points", "nodes", "permissions"}
)
_NODE_ALLOWED_KEYS: dict[str, frozenset[str]] = {
    "template": frozenset({"name", "kind", "template", "template_file", "output"}),
    "prompt": frozenset(
        {
            "name",
            "kind",
            "template",
            "template_file",
            "output",
            "role",
            "messages_output",
        }
    ),
    "map": frozenset({"name", "kind", "mapping"}),
    "if": frozenset({"name", "kind", "condition", "output", "then", "else"}),
}
_CONDITION_OPS = frozenset({"==", "!=", "in", "exists", "and", "or", "not"})

_NODE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_STATE_PATH_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_PLACEHOLDER_RE = re.compile(r"\{\{(.*?)\}\}", re.DOTALL)
_BLOCK_SCALAR_RE = re.compile(r"^[|>][+-]?$")
_INT_RE = re.compile(r"^[-+]?\d+$")
_FLOAT_RE = re.compile(r"^[-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?$")

_MISSING = object()


# --- 最小安全 YAML 子集解析器 -------------------------------------------------


def _parse_yaml_subset(text: str, *, source: str) -> Any:
    """解析插件 manifest 需要的安全 YAML 子集（不依赖 PyYAML，不支持标签/锚点）。"""
    return _YamlSubsetParser(text, source=source).parse()


class _YamlSubsetParser:
    """缩进式 YAML 子集：mapping / list / 标量 / 行内列表 / 块标量 `|` `>`。

    不支持锚点、别名、标签、多文档；遇到不支持结构直接 `VALIDATION` 失败。
    """

    def __init__(self, text: str, *, source: str) -> None:
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        self.lines = normalized.split("\n")
        # 物理行数：末尾换行产生的尾随空元素不计入，但多尾随空行仍按物理空行计数。
        physical_lines = len(self.lines) - (1 if normalized.endswith("\n") else 0)
        if physical_lines > DECLARATIVE_MAX_YAML_LINES:
            raise PluginValidationError(
                f"{source} YAML 行数超过上限：{physical_lines} > {DECLARATIVE_MAX_YAML_LINES}"
            )
        self.source = source
        self.pos = 0
        self._depth = 0

    def _fail(self, message: str, *, line: int | None = None) -> PluginValidationError:
        where = f"（行 {line}）" if line is not None else ""
        return PluginValidationError(f"{self.source} YAML 解析失败：{message}{where}")

    def parse(self) -> Any:
        self._skip_ignorable()
        if self.pos >= len(self.lines):
            raise self._fail("内容为空")
        indent = self._indent(self.pos)
        value = self._parse_node(indent)
        self._skip_ignorable()
        if self.pos < len(self.lines):
            raise self._fail("缩进或结构非法", line=self.pos + 1)
        return value

    def _skip_ignorable(self) -> None:
        while self.pos < len(self.lines):
            stripped = self.lines[self.pos].strip()
            if not stripped or stripped.startswith("#"):
                self.pos += 1
                continue
            break

    def _indent(self, index: int) -> int:
        line = self.lines[index]
        leading = len(line) - len(line.lstrip(" \t"))
        if "\t" in line[:leading]:
            raise self._fail("缩进不得使用 Tab", line=index + 1)
        return leading

    def _parse_node(self, indent: int) -> Any:
        self._skip_ignorable()
        if self.pos >= len(self.lines):
            return None
        cur = self._indent(self.pos)
        if cur != indent:
            raise self._fail("缩进不一致", line=self.pos + 1)
        self._depth += 1
        if self._depth > DECLARATIVE_MAX_NESTING_DEPTH:
            self._depth -= 1
            raise self._fail(
                f"嵌套深度超过上限 {DECLARATIVE_MAX_NESTING_DEPTH}", line=self.pos + 1
            )
        try:
            content = self.lines[self.pos][cur:]
            if content == "-" or content.startswith("- "):
                return self._parse_list(indent)
            return self._parse_map(indent)
        finally:
            self._depth -= 1

    def _parse_map(self, indent: int) -> dict[str, Any]:
        result: dict[str, Any] = {}
        while True:
            self._skip_ignorable()
            if self.pos >= len(self.lines):
                break
            cur = self._indent(self.pos)
            if cur < indent:
                break
            if cur > indent:
                raise self._fail("缩进非法", line=self.pos + 1)
            content = self.lines[self.pos][cur:]
            if content == "-" or content.startswith("- "):
                break
            line_no = self.pos + 1
            key, rest = self._split_mapping_entry(content, line_no=line_no)
            if key in result:
                raise self._fail(f"键重复：{key!r}", line=line_no)
            self.pos += 1
            result[key] = self._parse_value(rest, indent, line_no=line_no)
        return result

    def _parse_list(self, indent: int) -> list[Any]:
        items: list[Any] = []
        while True:
            self._skip_ignorable()
            if self.pos >= len(self.lines):
                break
            cur = self._indent(self.pos)
            if cur != indent:
                if cur > indent:
                    raise self._fail("列表缩进非法", line=self.pos + 1)
                break
            content = self.lines[self.pos][cur:]
            if not (content == "-" or content.startswith("- ")):
                break
            line_no = self.pos + 1
            after = content[1:]
            if not after.strip():
                self.pos += 1
                self._skip_ignorable()
                if self.pos < len(self.lines) and self._indent(self.pos) > indent:
                    items.append(self._parse_node(self._indent(self.pos)))
                else:
                    items.append(None)
                continue
            stripped_after = after.lstrip(" ")
            pad = len(after) - len(stripped_after)
            content_indent = cur + 1 + pad
            self.pos += 1
            if self._looks_like_mapping_entry(stripped_after):
                items.append(
                    self._parse_mapping_item(
                        stripped_after, content_indent, line_no=line_no
                    )
                )
            else:
                items.append(self._parse_value(stripped_after, indent, line_no=line_no))
        return items

    def _parse_mapping_item(
        self, first_content: str, content_indent: int, *, line_no: int
    ) -> dict[str, Any]:
        result: dict[str, Any] = {}
        key, rest = self._split_mapping_entry(first_content, line_no=line_no)
        result[key] = self._parse_value(rest, content_indent, line_no=line_no)
        while True:
            self._skip_ignorable()
            if self.pos >= len(self.lines):
                break
            cur = self._indent(self.pos)
            if cur != content_indent:
                if cur > content_indent:
                    raise self._fail("列表项缩进非法", line=self.pos + 1)
                break
            content = self.lines[self.pos][cur:]
            if content == "-" or content.startswith("- "):
                break
            key_line = self.pos + 1
            key, rest = self._split_mapping_entry(content, line_no=key_line)
            if key in result:
                raise self._fail(f"键重复：{key!r}", line=key_line)
            self.pos += 1
            result[key] = self._parse_value(rest, content_indent, line_no=key_line)
        return result

    def _looks_like_mapping_entry(self, content: str) -> bool:
        try:
            self._split_mapping_entry(content, line_no=0)
        except PluginValidationError:
            return False
        return True

    def _split_mapping_entry(self, content: str, *, line_no: int) -> tuple[str, str]:
        in_quote: str | None = None
        escaped = False
        colon = -1
        for index, ch in enumerate(content):
            if in_quote is not None:
                if in_quote == '"' and ch == "\\" and not escaped:
                    escaped = True
                    continue
                if ch == in_quote and not escaped:
                    in_quote = None
                escaped = False
                continue
            if ch in ('"', "'"):
                in_quote = ch
                continue
            if ch == ":":
                nxt = content[index + 1 : index + 2]
                if nxt in ("", " ", "\t"):
                    colon = index
                    break
        if colon < 0:
            raise self._fail(f"缺少 `key: value` 结构：{content!r}", line=line_no)
        raw_key = content[:colon].strip()
        if not raw_key:
            raise self._fail("键不得为空", line=line_no)
        key = self._parse_scalar(raw_key)
        if not isinstance(key, str) or not key:
            raise self._fail(f"键必须是字符串：{raw_key!r}", line=line_no)
        if raw_key.startswith(("&", "*", "!", "[", "{")):
            raise self._fail(f"不支持 YAML 高级语法：{raw_key!r}", line=line_no)
        rest = content[colon + 1 :]
        return key, rest

    def _parse_value(self, rest: str, parent_indent: int, *, line_no: int) -> Any:
        text = rest.strip()
        if text.startswith(("&", "*", "!")):
            raise self._fail(f"不支持 YAML 锚点/别名/标签：{text!r}", line=line_no)
        text = self._strip_inline_comment(text).strip()
        if not text:
            self._skip_ignorable()
            if self.pos < len(self.lines):
                next_indent = self._indent(self.pos)
                if next_indent > parent_indent:
                    return self._parse_node(next_indent)
            return None
        if _BLOCK_SCALAR_RE.fullmatch(text):
            return self._parse_block_scalar(text, parent_indent)
        if text.startswith("["):
            return self._parse_inline_list(text, line_no=line_no)
        if text.startswith("{"):
            raise self._fail(
                "不支持行内对象语法（请使用缩进 mapping 或 plugin.json）", line=line_no
            )
        return self._parse_scalar(text, line_no=line_no)

    def _strip_inline_comment(self, text: str) -> str:
        in_quote: str | None = None
        escaped = False
        for index, ch in enumerate(text):
            if in_quote is not None:
                if in_quote == '"' and ch == "\\" and not escaped:
                    escaped = True
                    continue
                if ch == in_quote and not escaped:
                    in_quote = None
                escaped = False
                continue
            if ch in ('"', "'"):
                in_quote = ch
                continue
            if ch == "#" and (index == 0 or text[index - 1] in (" ", "\t")):
                return text[:index]
        return text

    def _parse_block_scalar(self, header: str, parent_indent: int) -> str:
        style = header[0]
        chomp = header[1:] if len(header) > 1 else ""
        raw_lines: list[str] = []
        block_indent: int | None = None
        while self.pos < len(self.lines):
            line = self.lines[self.pos]
            if not line.strip():
                raw_lines.append("")
                self.pos += 1
                continue
            cur = len(line) - len(line.lstrip(" "))
            if cur <= parent_indent:
                break
            if block_indent is None or cur < block_indent:
                block_indent = cur
            raw_lines.append(line)
            self.pos += 1
        if block_indent is None:
            block_indent = parent_indent + 1
        content_lines: list[str] = []
        for raw in raw_lines:
            if not raw.strip():
                content_lines.append("")
            else:
                content_lines.append(raw[block_indent:] if len(raw) >= block_indent else raw.lstrip(" "))
        trailing_blank = 0
        while content_lines and content_lines[-1] == "":
            content_lines.pop()
            trailing_blank += 1
        if style == ">":
            chunks: list[str] = []
            buffer: list[str] = []
            for line in content_lines:
                if line == "":
                    if buffer:
                        chunks.append(" ".join(buffer))
                        buffer = []
                    chunks.append("")
                else:
                    buffer.append(line)
            if buffer:
                chunks.append(" ".join(buffer))
            base = "\n".join(chunks)
        else:
            base = "\n".join(content_lines)
        if chomp == "-":
            return base
        if chomp == "+":
            if not base and trailing_blank == 0:
                return ""
            return base + "\n" * (trailing_blank + 1)
        if not base:
            return ""
        return base + "\n"

    def _parse_inline_list(self, text: str, *, line_no: int, depth: int = 0) -> list[Any]:
        if depth > DECLARATIVE_MAX_NESTING_DEPTH:
            raise self._fail(
                f"嵌套深度超过上限 {DECLARATIVE_MAX_NESTING_DEPTH}", line=line_no
            )
        if not text.endswith("]"):
            raise self._fail(f"行内列表未闭合：{text!r}", line=line_no)
        inner = text[1:-1].strip()
        if not inner:
            return []
        items: list[str] = []
        buffer: list[str] = []
        in_quote: str | None = None
        escaped = False
        depth = 0
        for ch in inner:
            if in_quote is not None:
                buffer.append(ch)
                if in_quote == '"' and ch == "\\" and not escaped:
                    escaped = True
                    continue
                if ch == in_quote and not escaped:
                    in_quote = None
                escaped = False
                continue
            if ch in ('"', "'"):
                in_quote = ch
                buffer.append(ch)
                continue
            if ch == "[":
                depth += 1
                buffer.append(ch)
                continue
            if ch == "]":
                depth -= 1
                if depth < 0:
                    raise self._fail("行内列表括号不匹配", line=line_no)
                buffer.append(ch)
                continue
            if ch == "," and depth == 0:
                items.append("".join(buffer).strip())
                buffer = []
                continue
            buffer.append(ch)
        if in_quote is not None or depth != 0:
            raise self._fail("行内列表未闭合", line=line_no)
        tail = "".join(buffer).strip()
        if tail:
            items.append(tail)
        elif items:
            raise self._fail("行内列表含空项", line=line_no)
        parsed: list[Any] = []
        for item in items:
            if not item:
                raise self._fail("行内列表含空项", line=line_no)
            if item.startswith("["):
                parsed.append(self._parse_inline_list(item, line_no=line_no, depth=depth + 1))
            else:
                parsed.append(self._parse_scalar(item, line_no=line_no))
        return parsed

    def _parse_scalar(self, text: str, *, line_no: int = 0) -> Any:
        value = text.strip()
        if not value:
            return None
        if value.startswith('"'):
            if not value.endswith('"') or len(value) < 2:
                raise self._fail(f"双引号字符串未闭合：{value!r}", line=line_no)
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError as exc:
                raise self._fail(f"双引号字符串非法：{value!r}", line=line_no) from exc
            return parsed
        if value.startswith("'"):
            if not value.endswith("'") or len(value) < 2:
                raise self._fail(f"单引号字符串未闭合：{value!r}", line=line_no)
            return value[1:-1].replace("''", "'")
        lower = value.lower()
        if lower in ("null", "~"):
            return None
        if lower in ("true", "false"):
            return lower == "true"
        if _INT_RE.fullmatch(value):
            try:
                return int(value)
            except ValueError:
                return value
        if ("." in value or "e" in lower) and _FLOAT_RE.fullmatch(value):
            try:
                return float(value)
            except ValueError:
                return value
        return value


# --- 声明式 manifest 数据模型 -------------------------------------------------


@dataclass(frozen=True)
class DeclarativeNodeSpec:
    """校验后的单节点声明（`kind` 白名单内）。"""

    name: str
    kind: str
    output: str = ""
    template: str | None = None
    template_file: str | None = None
    role: str = "user"
    messages_output: str | None = None
    mapping: tuple[tuple[str, str], ...] = ()
    condition: Mapping[str, Any] | None = None
    has_then: bool = False
    then_value: Any = None
    has_else: bool = False
    else_value: Any = None


@dataclass(frozen=True)
class DeclarativeSpec:
    """校验后的声明式插件 manifest（不执行任何代码）。"""

    manifest_file: str
    name: str
    version: str
    api_version: str
    extension_points: tuple[str, ...]
    permissions: tuple[str, ...]
    nodes: tuple[DeclarativeNodeSpec, ...]
    referenced_files: tuple[str, ...]


# --- manifest 解析与校验 ------------------------------------------------------


def _json_object_pairs_hook(manifest_file: str) -> Any:
    def hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise PluginValidationError(f"{manifest_file} JSON 键重复：{key!r}")
            result[key] = value
        return result

    return hook


def _check_structure_depth(
    data: Any, *, source: str, max_depth: int = DECLARATIVE_MAX_NESTING_DEPTH
) -> None:
    """迭代检查容器嵌套深度（避免递归调用在超深结构上触发 RecursionError）。"""
    stack: list[tuple[Any, int]] = [(data, 1)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, Mapping):
            if depth > max_depth:
                raise PluginValidationError(
                    f"{source} 结构嵌套深度超过上限：{max_depth}"
                )
            stack.extend((child, depth + 1) for child in value.values())
        elif isinstance(value, (list, tuple)):
            if depth > max_depth:
                raise PluginValidationError(
                    f"{source} 结构嵌套深度超过上限：{max_depth}"
                )
            stack.extend((child, depth + 1) for child in value)


def _decode_manifest_text(manifest_bytes: bytes, manifest_file: str) -> Mapping[str, Any]:
    if len(manifest_bytes) > DECLARATIVE_MAX_MANIFEST_BYTES:
        raise PluginValidationError(
            f"{manifest_file} 超过大小上限：{len(manifest_bytes)} > {DECLARATIVE_MAX_MANIFEST_BYTES}"
        )
    try:
        text = manifest_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PluginValidationError(f"{manifest_file} 不是合法 UTF-8：{exc}") from exc
    text = text.removeprefix("\ufeff")
    data: Any
    if manifest_file.endswith(".json"):
        try:
            data = json.loads(text, object_pairs_hook=_json_object_pairs_hook(manifest_file))
        except PluginValidationError:
            raise
        except json.JSONDecodeError as exc:
            raise PluginValidationError(f"{manifest_file} 解析失败：{exc.msg}") from exc
        except (RecursionError, ValueError) as exc:
            raise PluginValidationError(f"{manifest_file} 解析失败：{exc}") from exc
    else:
        data = _parse_yaml_subset(text, source=manifest_file)
    _check_structure_depth(data, source=manifest_file)
    if not isinstance(data, Mapping):
        raise PluginValidationError(f"{manifest_file} 顶层必须是对象（mapping）")
    return data


def _collect_referenced_files(data: Any) -> tuple[str, ...]:
    """从原始 manifest 数据中收集 `template_file` 引用（用于读取+哈希 pinned 字节）。"""
    if not isinstance(data, Mapping):
        return ()
    nodes = data.get("nodes")
    if not isinstance(nodes, list):
        return ()
    if len(nodes) > DECLARATIVE_MAX_NODES:
        raise PluginValidationError(
            f"nodes 数量超过上限：{len(nodes)} > {DECLARATIVE_MAX_NODES}"
        )
    refs: list[str] = []
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        template_file = node.get("template_file")
        if template_file is None:
            continue
        if not isinstance(template_file, str) or not template_file:
            raise PluginValidationError(
                f"template_file 必须是非空字符串：{template_file!r}"
            )
        _validate_relative_entry(template_file)
        if template_file in DECLARATIVE_MANIFEST_FILES:
            raise PluginValidationError(
                f"template_file 不得指向 manifest 自身：{template_file!r}"
            )
        if template_file not in refs:
            refs.append(template_file)
            if len(refs) > DECLARATIVE_MAX_REFERENCED_FILES:
                raise PluginValidationError(
                    f"引用的模板文件数量超过上限：{DECLARATIVE_MAX_REFERENCED_FILES}"
                )
    return tuple(refs)


def _raise_issues(issues: list[tuple[str, str]]) -> None:
    codes = [code for code, _ in issues]
    primary = resolve_error_code(codes)
    primary_message = next(message for code, message in issues if code == primary)
    additional = tuple(dict.fromkeys(code for code in codes if code != primary))
    details: dict[str, Any] | None = {"additional": additional} if additional else None
    if primary == "PATH_ESCAPE":
        raise PluginPathError(primary_message, details=details)
    if primary == "API_VERSION":
        from .errors import PluginApiVersionError

        raise PluginApiVersionError(primary_message, details=details)
    raise PluginValidationError(primary_message, details=details)


def parse_declarative_manifest(manifest_bytes: bytes, manifest_file: str) -> DeclarativeSpec:
    """解析并完整校验声明式 manifest（未知字段/kind/类型错误 -> VALIDATION）。"""
    data = _decode_manifest_text(manifest_bytes, manifest_file)
    issues: list[tuple[str, str]] = []
    if "sha256" in data:
        issues.append(
            ("VALIDATION", f"{manifest_file} 不允许出现 sha256 字段（权威哈希只在 allowlist）")
        )
    unknown = sorted(set(data) - _MANIFEST_KEYS - {"sha256"})
    if unknown:
        issues.append(
            (
                "VALIDATION",
                f"{manifest_file} 含未知字段：{unknown}（合法字段：{sorted(_MANIFEST_KEYS)}）",
            )
        )

    name = data.get("name")
    if not isinstance(name, str) or not name:
        issues.append(("VALIDATION", f"{manifest_file} 的 name 必须是非空字符串：{name!r}"))
        name = ""
    version = data.get("version")
    if not isinstance(version, str) or not version:
        issues.append(
            ("VALIDATION", f"{manifest_file} 的 version 必须是非空字符串：{version!r}")
        )
        version = ""
    api_version = data.get("api_version")
    if not isinstance(api_version, str) or api_version != SUPPORTED_API_VERSION:
        issues.append(
            (
                "API_VERSION",
                (f'{manifest_file} 的 api_version 必须精确为字符串 "{SUPPORTED_API_VERSION}"：'
                f"{api_version!r}"),
            )
        )
        api_version = SUPPORTED_API_VERSION

    raw_points = data.get("extension_points", list(SUPPORTED_EXTENSION_POINTS))
    extension_points: tuple[str, ...] = ()
    if not isinstance(raw_points, (list, tuple)) or not all(
        isinstance(point, str) and point for point in raw_points
    ):
        issues.append(
            ("VALIDATION", f"{manifest_file} 的 extension_points 必须是字符串列表：{raw_points!r}")
        )
    else:
        bad_points = [point for point in raw_points if point not in SUPPORTED_EXTENSION_POINTS]
        if bad_points:
            issues.append(("VALIDATION", f"不支持的扩展点：{bad_points!r}"))
        else:
            extension_points = tuple(raw_points)

    raw_permissions = data.get("permissions", [])
    permissions: tuple[str, ...] = ()
    if not isinstance(raw_permissions, (list, tuple)) or not all(
        isinstance(item, str) and item for item in raw_permissions
    ):
        issues.append(
            ("VALIDATION", f"{manifest_file} 的 permissions 必须是字符串列表：{raw_permissions!r}")
        )
    else:
        permissions = tuple(raw_permissions)

    raw_nodes = data.get("nodes")
    node_specs: list[DeclarativeNodeSpec] = []
    referenced: list[str] = []
    if not isinstance(raw_nodes, list):
        issues.append(("VALIDATION", f"{manifest_file} 的 nodes 必须是列表：{raw_nodes!r}"))
    elif len(raw_nodes) > DECLARATIVE_MAX_NODES:
        issues.append(
            (
                "VALIDATION",
                f"{manifest_file} 的 nodes 数量超过上限：{len(raw_nodes)} > {DECLARATIVE_MAX_NODES}",
            )
        )
    else:
        seen_names: set[str] = set()
        for index, raw_node in enumerate(raw_nodes):
            if not isinstance(raw_node, Mapping):
                issues.append(("VALIDATION", f"nodes[{index}] 必须是对象"))
                continue
            try:
                spec = _parse_node_spec(raw_node, index)
            except PluginError as exc:
                issues.append((exc.code, str(exc)))
                continue
            if spec.name in seen_names:
                issues.append(("VALIDATION", f"节点类型名重复声明：{spec.name!r}"))
                continue
            seen_names.add(spec.name)
            node_specs.append(spec)
            if spec.template_file is not None and spec.template_file not in referenced:
                referenced.append(spec.template_file)

    if issues:
        _raise_issues(issues)

    return DeclarativeSpec(
        manifest_file=manifest_file,
        name=name,
        version=version,
        api_version=api_version,
        extension_points=extension_points,
        permissions=permissions,
        nodes=tuple(node_specs),
        referenced_files=tuple(referenced),
    )


def _optional_nonempty_str(
    raw: Mapping[str, Any], key: str, default: str, *, node_name: str
) -> str:
    if key not in raw:
        return default
    value = raw[key]
    if not isinstance(value, str) or not value:
        raise PluginValidationError(
            f"节点 {node_name!r} 的 {key} 必须是非空字符串：{value!r}"
        )
    return value


def _parse_node_spec(raw: Mapping[str, Any], index: int) -> DeclarativeNodeSpec:
    raw_name = raw.get("name")
    if not isinstance(raw_name, str) or not _NODE_NAME_RE.fullmatch(raw_name):
        raise PluginValidationError(
            f"nodes[{index}].name 必须匹配 {_NODE_NAME_RE.pattern}：{raw_name!r}"
        )
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in DECLARATIVE_NODE_KINDS:
        raise PluginValidationError(
            f"节点 {raw_name!r} 的 kind 不支持：{kind!r}（允许：{sorted(DECLARATIVE_NODE_KINDS)}）"
        )
    allowed = _NODE_ALLOWED_KEYS[kind]
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise PluginValidationError(
            f"节点 {raw_name!r}（kind={kind}）含未知字段：{unknown}（允许：{sorted(allowed)}）"
        )
    if kind in ("template", "prompt"):
        return _parse_template_node(raw, raw_name, kind)
    if kind == "map":
        return _parse_map_node(raw, raw_name)
    return _parse_if_node(raw, raw_name)


def _parse_template_node(raw: Mapping[str, Any], name: str, kind: str) -> DeclarativeNodeSpec:
    has_inline = "template" in raw
    has_file = "template_file" in raw
    if has_inline == has_file:
        raise PluginValidationError(
            f"节点 {name!r} 必须且只能提供 template / template_file 之一"
        )
    template: str | None = None
    template_file: str | None = None
    if has_inline:
        value = raw["template"]
        if not isinstance(value, str):
            raise PluginValidationError(f"节点 {name!r} 的 template 必须是字符串")
        _compile_template(value, source=f"节点 {name!r}")
        template = value
    else:
        value = raw["template_file"]
        if not isinstance(value, str) or not value:
            raise PluginValidationError(f"节点 {name!r} 的 template_file 必须是非空字符串")
        _validate_relative_entry(value)
        if value in DECLARATIVE_MANIFEST_FILES:
            raise PluginValidationError(
                f"节点 {name!r} 的 template_file 不得指向 manifest：{value!r}"
            )
        template_file = value
    output = _optional_nonempty_str(
        raw, "output", "text" if kind == "template" else "prompt", node_name=name
    )
    role = "user"
    messages_output: str | None = None
    if kind == "prompt":
        role = _optional_nonempty_str(raw, "role", "user", node_name=name)
        if "messages_output" in raw:
            value = raw["messages_output"]
            if not isinstance(value, str) or not value:
                raise PluginValidationError(
                    f"节点 {name!r} 的 messages_output 必须是非空字符串：{value!r}"
                )
            if value == output:
                raise PluginValidationError(
                    f"节点 {name!r} 的 messages_output 不得与 output 相同：{value!r}"
                )
            messages_output = value
    return DeclarativeNodeSpec(
        name=name,
        kind=kind,
        output=output,
        template=template,
        template_file=template_file,
        role=role,
        messages_output=messages_output,
    )


def _parse_map_node(raw: Mapping[str, Any], name: str) -> DeclarativeNodeSpec:
    mapping_raw = raw.get("mapping")
    if not isinstance(mapping_raw, Mapping) or not mapping_raw:
        raise PluginValidationError(f"节点 {name!r} 的 mapping 必须是非空对象")
    entries: list[tuple[str, str]] = []
    for target, source in mapping_raw.items():
        if not isinstance(target, str) or not target:
            raise PluginValidationError(
                f"节点 {name!r} 的 mapping 输出字段必须是非空字符串：{target!r}"
            )
        if not _is_safe_state_path(source):
            raise PluginValidationError(
                f"节点 {name!r} 的 mapping[{target!r}] 必须是安全状态路径：{source!r}"
            )
        entries.append((target, source))
    return DeclarativeNodeSpec(name=name, kind="map", mapping=tuple(entries))


def _parse_if_node(raw: Mapping[str, Any], name: str) -> DeclarativeNodeSpec:
    if "condition" not in raw:
        raise PluginValidationError(f"节点 {name!r} 缺少 condition")
    condition = _validate_condition(raw["condition"], source=f"节点 {name!r}")
    output = _optional_nonempty_str(raw, "output", "result", node_name=name)
    return DeclarativeNodeSpec(
        name=name,
        kind="if",
        output=output,
        condition=condition,
        has_then="then" in raw,
        then_value=raw.get("then"),
        has_else="else" in raw,
        else_value=raw.get("else"),
    )


def _validate_condition(
    raw: Any, *, source: str, depth: int = 1
) -> Mapping[str, Any]:
    if depth > DECLARATIVE_MAX_NESTING_DEPTH:
        raise PluginValidationError(
            f"{source} 的 condition 嵌套深度超过上限：{DECLARATIVE_MAX_NESTING_DEPTH}"
        )
    if not isinstance(raw, Mapping):
        raise PluginValidationError(f"{source} 的 condition 必须是对象")
    op = raw.get("op")
    if not isinstance(op, str) or op not in _CONDITION_OPS:
        raise PluginValidationError(
            f"{source} 的 condition 操作符不支持：{op!r}（允许：{sorted(_CONDITION_OPS)}）"
        )
    keys = set(raw)
    if op in ("==", "!="):
        if keys != {"op", "path", "value"}:
            raise PluginValidationError(
                f"{source} 的 condition({op}) 必须且只能包含 op/path/value：{sorted(keys)}"
            )
        path = _require_state_path(raw["path"], source=source)
        return {"op": op, "path": path, "value": raw["value"]}
    if op == "in":
        if keys != {"op", "path", "values"}:
            raise PluginValidationError(
                f"{source} 的 condition(in) 必须且只能包含 op/path/values：{sorted(keys)}"
            )
        path = _require_state_path(raw["path"], source=source)
        values = raw["values"]
        if not isinstance(values, (list, tuple)):
            raise PluginValidationError(f"{source} 的 condition(in).values 必须是列表")
        return {"op": op, "path": path, "values": tuple(values)}
    if op == "exists":
        if keys != {"op", "path"}:
            raise PluginValidationError(
                f"{source} 的 condition(exists) 必须且只能包含 op/path：{sorted(keys)}"
            )
        path = _require_state_path(raw["path"], source=source)
        return {"op": op, "path": path}
    if op in ("and", "or"):
        if keys != {"op", "args"}:
            raise PluginValidationError(
                f"{source} 的 condition({op}) 必须且只能包含 op/args：{sorted(keys)}"
            )
        args = raw["args"]
        if not isinstance(args, (list, tuple)) or not args:
            raise PluginValidationError(f"{source} 的 condition({op}).args 必须是非空列表")
        return {
            "op": op,
            "args": tuple(
                _validate_condition(item, source=source, depth=depth + 1) for item in args
            ),
        }
    if op == "not":
        if keys != {"op", "arg"}:
            raise PluginValidationError(
                f"{source} 的 condition(not) 必须且只能包含 op/arg：{sorted(keys)}"
            )
        return {
            "op": op,
            "arg": _validate_condition(raw["arg"], source=source, depth=depth + 1),
        }
    raise PluginValidationError(f"{source} 的 condition 操作符不支持：{op!r}")


def _is_safe_state_path(value: Any) -> bool:
    if not isinstance(value, str) or not _STATE_PATH_RE.fullmatch(value):
        return False
    return all(
        not (segment.startswith("__") or segment.endswith("__"))
        for segment in value.split(".")
    )


def _require_state_path(value: Any, *, source: str) -> str:
    if not _is_safe_state_path(value):
        raise PluginValidationError(f"{source} 的状态路径非法：{value!r}")
    return str(value)


# --- 模板安全渲染 -------------------------------------------------------------


def _compile_template(text: str, *, source: str) -> tuple[tuple[str, str], ...]:
    """把 `{{path}}` 模板编译为 literal/path 片段；非法表达式直接 `VALIDATION`。"""
    if "{%" in text or "{#" in text:
        raise PluginValidationError(
            f"{source} 使用了不支持的模板语法（仅允许 {{{{path}}}} 占位符）"
        )
    parts: list[tuple[str, str]] = []
    pos = 0
    for match in _PLACEHOLDER_RE.finditer(text):
        literal = text[pos : match.start()]
        if "{{" in literal:
            raise PluginValidationError(f"{source} 模板占位符不完整或含嵌套表达式")
        expr = match.group(1).strip()
        if not _is_safe_state_path(expr):
            raise PluginValidationError(
                f"{source} 含非法占位符：{match.group(0)!r}（仅允许安全状态路径）"
            )
        parts.append(("literal", literal))
        parts.append(("path", expr))
        pos = match.end()
    tail = text[pos:]
    if "{{" in tail:
        raise PluginValidationError(f"{source} 模板占位符不完整：未闭合的 `{{{{`")
    parts.append(("literal", tail))
    return tuple(parts)


def _as_mapping(state: Any) -> Mapping[str, Any]:
    return state if isinstance(state, Mapping) else {}


def _resolve_path(state: Mapping[str, Any], path: str) -> Any:
    current: Any = state
    for segment in path.split("."):
        if isinstance(current, Mapping) and segment in current:
            current = current[segment]
        else:
            return _MISSING
    return current


def _stringify(value: Any) -> str:
    if value is _MISSING or value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _render_template(parts: tuple[tuple[str, str], ...], state: Mapping[str, Any]) -> str:
    chunks: list[str] = []
    for kind, text in parts:
        if kind == "literal":
            chunks.append(text)
        else:
            chunks.append(_stringify(_resolve_path(state, text)))
    return "".join(chunks)


def _eval_condition(condition: Mapping[str, Any], state: Mapping[str, Any]) -> bool:
    op = condition["op"]
    if op in ("==", "!="):
        value = _resolve_path(state, str(condition["path"]))
        if value is _MISSING:
            equal = False
        else:
            equal = bool(value == condition["value"])
        return equal if op == "==" else not equal
    if op == "in":
        value = _resolve_path(state, str(condition["path"]))
        if value is _MISSING:
            return False
        return any(bool(value == item) for item in condition["values"])
    if op == "exists":
        value = _resolve_path(state, str(condition["path"]))
        return value is not _MISSING and value is not None
    if op == "and":
        return all(_eval_condition(arg, state) for arg in condition["args"])
    if op == "or":
        return any(_eval_condition(arg, state) for arg in condition["args"])
    if op == "not":
        return not _eval_condition(condition["arg"], state)
    return False


def _template_factory(
    node: DeclarativeNodeSpec, parts: tuple[tuple[str, str], ...]
) -> NodeFactory:
    def factory(dag_node: DagNode) -> NodeFn:
        del dag_node

        def run(state: Mapping[str, Any]) -> Mapping[str, Any]:
            return {node.output: _render_template(parts, _as_mapping(state))}

        return run

    return factory


def _prompt_factory(
    node: DeclarativeNodeSpec, parts: tuple[tuple[str, str], ...]
) -> NodeFactory:
    def factory(dag_node: DagNode) -> NodeFn:
        del dag_node

        def run(state: Mapping[str, Any]) -> Mapping[str, Any]:
            rendered = _render_template(parts, _as_mapping(state))
            result: dict[str, Any] = {node.output: rendered}
            if node.messages_output is not None:
                result[node.messages_output] = [
                    {"role": node.role, "content": rendered}
                ]
            return result

        return run

    return factory


def _map_factory(node: DeclarativeNodeSpec) -> NodeFactory:
    def factory(dag_node: DagNode) -> NodeFn:
        del dag_node

        def run(state: Mapping[str, Any]) -> Mapping[str, Any]:
            mapping = _as_mapping(state)
            result: dict[str, Any] = {}
            for target, source in node.mapping:
                value = _resolve_path(mapping, source)
                result[target] = None if value is _MISSING else value
            return result

        return run

    return factory


def _if_factory(node: DeclarativeNodeSpec) -> NodeFactory:
    condition = node.condition
    if condition is None:  # pragma: no cover - 校验阶段保证
        raise PluginValidationError(f"节点 {node.name!r} 缺少 condition")

    def factory(dag_node: DagNode) -> NodeFn:
        del dag_node

        def run(state: Mapping[str, Any]) -> Mapping[str, Any]:
            matched = _eval_condition(condition, _as_mapping(state))
            if node.has_then or node.has_else:
                value = node.then_value if matched else node.else_value
                return {node.output: value}
            return {node.output: matched}

        return run

    return factory


def build_declarative_factories(
    spec: DeclarativeSpec, files: Mapping[str, bytes]
) -> dict[str, NodeFactory]:
    """从已校验的声明与 pinned 文件字节构建节点工厂（仅绑定声明的模板文件）。"""
    factories: dict[str, NodeFactory] = {}
    for node in spec.nodes:
        if node.kind in ("template", "prompt"):
            if node.template is not None:
                text = node.template
                source = f"节点 {node.name!r}"
            else:
                rel = node.template_file
                if rel is None:  # pragma: no cover - 校验阶段保证
                    raise PluginValidationError(f"节点 {node.name!r} 缺少模板来源")
                raw_bytes = files.get(rel)
                if raw_bytes is None:
                    raise PluginIntegrityError(f"pinned 字节缺少引用文件：{rel!r}")
                try:
                    text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    raise PluginValidationError(
                        f"模板文件 {rel!r} 不是合法 UTF-8：{exc}"
                    ) from exc
                text = text.removeprefix("\ufeff")
                source = f"模板文件 {rel!r}"
            parts = _compile_template(text, source=source)
            if node.kind == "template":
                factories[node.name] = _template_factory(node, parts)
            else:
                factories[node.name] = _prompt_factory(node, parts)
        elif node.kind == "map":
            factories[node.name] = _map_factory(node)
        else:
            factories[node.name] = _if_factory(node)
    return factories


# --- pinned 读取（路径安全 + TOCTOU + 全声明文件哈希） ------------------------


def _resolve_declarative_root(path: str | Path) -> tuple[Path, str]:
    """解析声明式插件根与 manifest 相对名（校验路径 / 符号链接 / 收敛）。"""
    if not isinstance(path, (str, os.PathLike)):
        raise PluginPathError(f"插件路径类型非法：{type(path).__name__}")
    try:
        raw_text = os.fspath(path)
    except TypeError as exc:
        raise PluginPathError(f"插件路径非法：{path!r}（{exc}）") from exc
    if isinstance(raw_text, bytes) or "\x00" in raw_text:
        raise PluginPathError("插件路径不得为 bytes 或含 NUL")
    if not raw_text.strip():
        raise PluginPathError("插件路径不得为空")
    try:
        raw = Path(path)
    except (TypeError, ValueError, OSError) as exc:
        raise PluginPathError(f"插件路径非法：{path!r}（{exc}）") from exc
    _assert_no_symlink_chain(raw)
    if _is_link(raw):
        raise PluginPathError(f"插件根不得是符号链接：{raw}")
    try:
        exists = raw.exists()
    except (OSError, ValueError) as exc:
        raise PluginPathError(f"插件路径非法：{path!r}（{exc}）") from exc
    if not exists:
        raise PluginNotFoundError(f"插件路径不存在：{raw}")

    if raw.is_dir():
        root = raw
        marker = _unique_entry_marker(root)
        if marker is None:
            raise PluginNotFoundError(
                f"声明式插件入口不存在：{root}（需要且只能有 plugin.yaml / plugin.json 之一）"
            )
        if marker not in DECLARATIVE_MANIFEST_FILES:
            raise PluginNotFoundError(
                f"声明式插件入口不存在：{root}（目录唯一入口为 {marker!r}，不是声明式 manifest）"
            )
        manifest_rel = marker
    elif raw.is_file():
        if raw.name not in DECLARATIVE_MANIFEST_FILES:
            raise PluginPathError(
                f"声明式插件入口必须是 plugin.yaml / plugin.json，实际：{raw.name!r}"
            )
        root = raw.parent
        marker = _unique_entry_marker(root)
        if marker != raw.name:
            raise PluginValidationError(
                f"声明式插件入口 {raw.name!r} 不是目录内唯一入口标记：{marker!r}"
            )
        manifest_rel = raw.name
    else:
        raise PluginPathError(f"插件路径必须是目录或声明式 manifest 文件：{raw}")

    if _is_link(root):
        raise PluginPathError(f"插件根不得是符号链接：{root}")
    try:
        root_resolved = root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise PluginPathError(f"插件根无法解析：{root}（{exc}）") from exc
    if not root_resolved.is_dir():
        raise PluginPathError(f"插件根必须是目录：{root_resolved}")
    manifest_path = root_resolved / manifest_rel
    if _is_link(manifest_path):
        raise PluginPathError(f"声明式 manifest 不得是符号链接：{manifest_path}")
    if not manifest_path.is_file():
        raise PluginNotFoundError(f"声明式 manifest 不存在：{manifest_path}")
    try:
        manifest_lstat = os.lstat(manifest_path)
    except OSError as exc:
        raise PluginIntegrityError(f"声明式 manifest 不可访问：{manifest_path}（{exc}）") from exc
    if _is_reparse_stat(manifest_lstat):
        raise PluginPathError(f"声明式 manifest 不得是重解析点：{manifest_path}")
    try:
        manifest_real = manifest_path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise PluginIntegrityError(f"声明式 manifest 无法解析：{exc}") from exc
    if manifest_real.parent != root_resolved or not manifest_real.is_relative_to(root_resolved):
        raise PluginIntegrityError(
            f"声明式 manifest 逃出插件根：{manifest_path} -> {manifest_real}"
        )
    return root_resolved, manifest_rel


_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _is_reparse_stat(st: os.stat_result) -> bool:
    """Windows 重解析点（reparse point）检查；其他平台无该属性时为 False。"""
    attributes = getattr(st, "st_file_attributes", 0)
    return bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT)


def _stat_identity(st: os.stat_result) -> tuple[Any, ...]:
    """稳定文件身份 `(st_dev, st_ino)`；`st_ino == 0` 不可唯一标识文件时 fail closed。"""
    if not getattr(st, "st_ino", 0):
        raise PluginIntegrityError("文件身份不可用（st_ino=0），拒绝读取（失败关闭）")
    return (st.st_dev, st.st_ino)


def _read_file_verified(
    root: Path,
    rel: str,
    *,
    missing_message: str,
    max_bytes: int,
) -> tuple[bytes, tuple[Any, ...]]:
    """在同一已打开 fd 上安全读取插件文件：no-follow + fstat 身份校验 + 后检。

    - 读取前 lstat 必须是普通文件、非符号链接/重解析点、大小不超过 `max_bytes`；
    - `os.open` 尽量附带 `O_NOFOLLOW`（POSIX），Windows 无该标志时依赖稳定的 fd
      `(st_dev, st_ino)` 身份校验；`st_ino == 0` 时 fail closed（`INTEGRITY`）；
    - 读取后重新 lstat + resolve(strict=True) 确认路径未漂移且仍在 `root` 内；
    - 返回 `(bytes, signature)`，signature 为基于 fd 身份与 realpath 的元组。
    """
    _validate_relative_entry(rel)
    current = root
    for segment in rel.split("/"):
        current = current / segment
        if _is_link(current):
            raise PluginPathError(f"插件文件不得是符号链接：{current}")
    path = root / rel
    try:
        pre = os.lstat(path)
    except FileNotFoundError as exc:
        raise PluginValidationError(missing_message) from exc
    except OSError as exc:
        raise PluginIntegrityError(f"插件文件读取期间不可访问：{rel!r}（{exc}）") from exc
    if stat.S_ISLNK(pre.st_mode) or _is_link(path) or _is_reparse_stat(pre):
        raise PluginPathError(f"插件文件不得是符号链接或重解析点：{path}")
    if not stat.S_ISREG(pre.st_mode):
        raise PluginValidationError(f"插件文件必须是普通文件：{rel!r}")
    if pre.st_size > max_bytes:
        raise PluginValidationError(
            f"插件文件 {rel!r} 超过大小上限：{pre.st_size} > {max_bytes}"
        )
    pre_identity = _stat_identity(pre)

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd: int = os.open(str(path), flags | nofollow)
    except FileNotFoundError as exc:
        raise PluginIntegrityError(f"读取插件文件时路径漂移：{path}") from exc
    except OSError as exc:
        if nofollow and exc.errno in (errno.ELOOP, errno.EMLINK):
            raise PluginPathError(f"插件文件不得是符号链接：{path}") from exc
        raise PluginIntegrityError(f"读取插件文件失败：{path}（{exc}）") from exc
    try:
        try:
            fst = os.fstat(fd)
        except OSError as exc:
            raise PluginIntegrityError(f"读取插件文件身份失败：{rel!r}（{exc}）") from exc
        if not stat.S_ISREG(fst.st_mode):
            raise PluginPathError(f"插件文件必须是普通文件：{rel!r}")
        if _is_reparse_stat(fst):
            raise PluginIntegrityError(f"读取插件文件时句柄指向重解析点：{rel!r}")
        fst_identity = _stat_identity(fst)
        if pre_identity != fst_identity:
            raise PluginIntegrityError(f"读取插件文件时文件身份发生漂移：{rel!r}")
        if fst.st_size > max_bytes:
            raise PluginValidationError(
                f"插件文件 {rel!r} 超过大小上限：{fst.st_size} > {max_bytes}"
            )
        with os.fdopen(fd, "rb", closefd=True) as handle:
            fd = -1
            data = handle.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > max_bytes:
        raise PluginValidationError(f"插件文件 {rel!r} 超过大小上限：{max_bytes}")

    try:
        post = os.lstat(path)
    except FileNotFoundError as exc:
        raise PluginIntegrityError(f"读取插件文件时路径漂移：{path}") from exc
    except OSError as exc:
        raise PluginIntegrityError(f"读取插件文件后不可访问：{rel!r}（{exc}）") from exc
    if stat.S_ISLNK(post.st_mode) or _is_link(path):
        raise PluginIntegrityError(f"读取插件文件期间路径被替换为符号链接：{rel!r}")
    if _is_reparse_stat(post):
        raise PluginIntegrityError(f"读取插件文件期间路径被替换为重解析点：{rel!r}")
    if (
        _stat_identity(post) != fst_identity
        or post.st_size != fst.st_size
        or post.st_mtime_ns != fst.st_mtime_ns
    ):
        raise PluginIntegrityError(f"读取插件文件期间路径被替换：{rel!r}")
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise PluginIntegrityError(f"插件文件无法解析：{rel!r}（{exc}）") from exc
    if not real.is_relative_to(root):
        raise PluginPathError(f"插件文件逃出插件根：{path} -> {real}")
    signature = (
        fst.st_dev,
        fst.st_ino,
        fst.st_size,
        fst.st_mtime_ns,
        fst.st_mode,
        str(real),
    )
    return data, signature


def _root_signature(root: Path) -> tuple[Any, ...]:
    try:
        st = os.lstat(root)
    except OSError as exc:
        raise PluginIntegrityError(f"插件根路径读取期间不可访问：{exc}") from exc
    _stat_identity(st)
    return (st.st_dev, st.st_ino)


def _file_signature(root: Path, rel: str, *, missing_message: str) -> tuple[Any, ...]:
    _validate_relative_entry(rel)
    current = root
    for segment in rel.split("/"):
        current = current / segment
        if _is_link(current):
            raise PluginPathError(f"插件文件不得是符号链接：{current}")
    path = root / rel
    if not path.exists():
        raise PluginValidationError(missing_message)
    if not path.is_file():
        raise PluginValidationError(f"插件文件必须是普通文件：{rel!r}")
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise PluginIntegrityError(f"插件文件读取期间不可访问：{rel!r}（{exc}）") from exc
    if _is_reparse_stat(st):
        raise PluginPathError(f"插件文件不得是重解析点：{path}")
    _stat_identity(st)
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise PluginIntegrityError(f"插件文件无法解析：{rel!r}（{exc}）") from exc
    if not real.is_relative_to(root):
        raise PluginIntegrityError(f"插件文件逃出插件根：{path} -> {real}")
    return (
        st.st_dev,
        st.st_ino,
        st.st_size,
        st.st_mtime_ns,
        st.st_mode,
        str(real),
    )


def read_pinned_declarative(path: str | Path) -> PinnedPlugin:
    """读取声明式插件全部声明文件原始字节并计算哈希（不执行任何代码）。"""
    root, manifest_rel = _resolve_declarative_root(path)
    pre_root_sig = _root_signature(root)
    manifest_bytes, pre_manifest_sig = _read_file_verified(
        root,
        manifest_rel,
        missing_message=f"声明式 manifest 不存在：{manifest_rel}",
        max_bytes=DECLARATIVE_MAX_MANIFEST_BYTES,
    )

    data = _decode_manifest_text(manifest_bytes, manifest_rel)
    refs = _collect_referenced_files(data)

    ref_sigs: dict[str, tuple[Any, ...]] = {}
    files: dict[str, bytes] = {manifest_rel: manifest_bytes}
    total_bytes = len(manifest_bytes)
    if total_bytes > DECLARATIVE_MAX_PACKAGE_BYTES:
        raise PluginValidationError(
            f"声明式插件总大小超过上限：{total_bytes} > {DECLARATIVE_MAX_PACKAGE_BYTES}"
        )
    for rel in refs:
        remaining = DECLARATIVE_MAX_PACKAGE_BYTES - total_bytes
        if remaining <= 0:
            raise PluginValidationError(
                f"声明式插件总大小超过上限：{DECLARATIVE_MAX_PACKAGE_BYTES}"
            )
        limit = min(DECLARATIVE_MAX_TEMPLATE_BYTES, remaining)
        content, sig = _read_file_verified(
            root,
            rel,
            missing_message=f"引用的模板文件不存在：{rel!r}",
            max_bytes=limit,
        )
        total_bytes += len(content)
        files[rel] = content
        ref_sigs[rel] = sig

    # 后检：重新解析根路径与每个声明文件的元数据/realpath，任何漂移 -> INTEGRITY 失败关闭。
    try:
        post_root, post_manifest_rel = _resolve_declarative_root(path)
        post_root_sig = _root_signature(post_root)
        post_manifest_sig = _file_signature(
            post_root, post_manifest_rel, missing_message=f"声明式 manifest 不存在：{post_manifest_rel}"
        )
    except (PluginPathError, PluginNotFoundError, PluginIntegrityError, PluginValidationError) as exc:
        raise PluginIntegrityError(f"读取期间声明式插件路径漂移：{exc}") from exc
    if (
        post_root != root
        or post_manifest_rel != manifest_rel
        or post_root_sig != pre_root_sig
        or post_manifest_sig != pre_manifest_sig
    ):
        raise PluginIntegrityError("读取期间声明式插件路径或元数据发生漂移（失败关闭）")
    for rel in refs:
        try:
            post_sig = _file_signature(
                root, rel, missing_message=f"引用的模板文件不存在：{rel!r}"
            )
        except (PluginPathError, PluginIntegrityError, PluginValidationError) as exc:
            raise PluginIntegrityError(f"读取期间引用模板文件发生漂移：{rel!r}（{exc}）") from exc
        if post_sig != ref_sigs[rel]:
            raise PluginIntegrityError(f"读取期间引用模板文件发生漂移：{rel!r}")

    sha256 = compute_plugin_sha256(files)
    return PinnedPlugin(
        root=root,
        entry_bytes=manifest_bytes,
        manifest_bytes=None,
        sha256=sha256,
        manifest=None,
        format="declarative",
        files=MappingProxyType(files),
        entry_file=manifest_rel,
    )


__all__ = [
    "DECLARATIVE_MANIFEST_FILES",
    "DECLARATIVE_MANIFEST_JSON",
    "DECLARATIVE_MANIFEST_YAML",
    "DECLARATIVE_MAX_MANIFEST_BYTES",
    "DECLARATIVE_MAX_NESTING_DEPTH",
    "DECLARATIVE_MAX_NODES",
    "DECLARATIVE_MAX_PACKAGE_BYTES",
    "DECLARATIVE_MAX_REFERENCED_FILES",
    "DECLARATIVE_MAX_TEMPLATE_BYTES",
    "DECLARATIVE_MAX_YAML_LINES",
    "DECLARATIVE_NODE_KINDS",
    "DeclarativeNodeSpec",
    "DeclarativeSpec",
    "build_declarative_factories",
    "parse_declarative_manifest",
    "read_pinned_declarative",
]
