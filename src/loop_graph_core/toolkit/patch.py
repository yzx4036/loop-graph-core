"""unified diff 解析与补丁路径守卫（与 `patch -p1` 同语义）。

- `parse_patch`：解析 `---`/`+++` 头与 Git 扩展头（new/deleted file mode、
  rename/copy、old/new mode、binary），hunk 正文按行数消耗，不会被误认成新文件段；
- `patch_real_path`：模拟 `patch -p1` 的落地路径（先拒绝绝对路径 / 盘符 / `..`，
  再去掉第一段），空结果同样拒绝；
- `patch_target_paths`：补丁实际触碰的仓库相对路径（旧端 + 新端，`/dev/null` 丢弃）；
- `check_rel_path`：校验已是仓库相对路径的字符串；
- `patch_unavailable_reason`：系统 `patch` 不可用时的平台化失败原因（fail closed）。

提取自 bugfix-loop `tools.py` 的补丁解析段（逐字保留算法，只改模块归属）。
"""

from __future__ import annotations

import re
import shutil
import sys
from dataclasses import dataclass

#: Windows 盘符前缀（"C:" / "c:"）永远不是安全的相对路径。
_DRIVE_RE = re.compile(r"^[A-Za-z]:")

#: Unified-diff hunk 头：``@@ -old_start[,old_count] +new_start[,new_count] @@``。
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

#: 哨兵：「该头字段未出现」（``None`` 表示 /dev/null）。
_ABSENT = object()


@dataclass(frozen=True)
class PatchEntry:
    """diff 里的一个文件条目（跨头风格归一化）。

    `old_path` / `new_path` 是原始头路径（`/dev/null` 为 None）；`kind` ∈
    modify / create / delete / rename / copy / mode / binary；`mode` 是结果侧的
    Git mode（如 `100644`），补丁未声明时为 None。
    """

    old_path: str | None
    new_path: str | None
    kind: str
    mode: str | None = None


def find_patch() -> str | None:
    """系统 ``patch`` 可执行文件路径；不可用返回 None。"""
    return shutil.which("patch")


def patch_unavailable_reason() -> str | None:
    """`patch` 在 PATH 上时返回 None，否则返回带平台安装提示的失败原因。

    依赖系统 `patch` 的能力（补丁验证 / 非 git 仓库落地）必须 fail closed：
    没有它时明确失败，绝不静默通过。
    """
    if find_patch():
        return None
    if sys.platform == "win32":
        hint = (
            "install it first: Git for Windows ships patch (add its usr/bin "
            "to PATH) or install GNU patch (GnuWin32/MSYS2) and add it to PATH"
        )
    elif sys.platform == "darwin":
        hint = (
            "install it first: 'xcode-select --install' "
            "(Apple ships patch with the Command Line Tools)"
        )
    else:
        hint = (
            "install it first with your package manager "
            "(e.g. 'apt install patch' or 'dnf install patch')"
        )
    return (
        f"the system 'patch' command was not found on PATH "
        f"(platform: {sys.platform}); {hint}"
    )


def _unquote_c(text: str) -> str:
    """解码 Git 的 C 风格引号路径（``"a/b\\tc"``）为普通文本。"""
    escapes = {
        "a": "\a", "b": "\b", "f": "\f", "n": "\n", "r": "\r",
        "t": "\t", "v": "\v", '"': '"', "\\": "\\",
    }
    out: list[str] = []
    i = 1  # 跳过开引号
    while i < len(text):
        ch = text[i]
        if ch == '"':
            break
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            octal = re.match(r"[0-7]{1,3}", text[i + 1:])
            if octal:
                out.append(chr(int(octal.group(0), 8)))
                i += 1 + len(octal.group(0))
                continue
            out.append(escapes.get(nxt, nxt))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _take_quoted(text: str) -> tuple[str, str]:
    """弹出一个 C 风格引号路径：返回 ``(解码值, 剩余文本)``。"""
    if not text.startswith('"'):
        raise ValueError(f"expected a quoted path: {text!r}")
    i = 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == '"':
            return _unquote_c(text[: i + 1]), text[i + 1:]
        i += 1
    raise ValueError(f"unterminated quoted path: {text!r}")


def _header_path(rest: str) -> str | None:
    """从 ``---`` / ``+++`` 头尾部取路径。

    tab 之后是可选时间戳；普通空格属于文件名（git diff 对含空格的名字写
    ``--- a/foo bar.txt\\t``）。C 风格引号名先解码。
    """
    rest = rest.rstrip("\r")
    if not rest:
        return None
    if rest.startswith('"'):
        return _unquote_c(rest)
    return rest.split("\t", 1)[0] or None


def _meta_path(rest: str) -> str | None:
    """rename/copy 元数据行的路径（已是仓库相对路径）。"""
    rest = rest.rstrip("\r")
    if not rest:
        return None
    if rest.startswith('"'):
        return _unquote_c(rest)
    return rest


def _split_git_diff_paths(text: str) -> tuple[str, str]:
    """拆分 ``diff --git`` 行的两个路径。

    引号路径按精确解析；非引号路径按 ``a/<p> b/<p>`` 镜像形式匹配。
    无法无歧义拆分时抛 ``ValueError``（fail closed，绝不猜错目标）。
    """
    text = text.strip()
    if not text:
        raise ValueError("empty diff --git header")
    if text.startswith('"'):
        first, rest = _take_quoted(text)
        rest = rest.lstrip()
        second, tail = _take_quoted(rest)
        if tail.strip():
            raise ValueError(f"trailing garbage in diff --git header: {text!r}")
        return first, second
    candidates: list[tuple[str, str]] = []
    start = 0
    while True:
        index = text.find(" b/", start)
        if index < 0:
            break
        left, right = text[:index], text[index + 1:]
        if left.startswith("a/") and right.startswith("b/") and left[2:] == right[2:]:
            candidates.append((left, right))
        start = index + 1
    if len(candidates) == 1:
        return candidates[0]
    raise ValueError(f"ambiguous diff --git paths: {text!r}")


def _split_binary_paths(body: str) -> tuple[str, str]:
    """拆分 ``Binary files a/x and b/x differ`` 行的两个路径。"""
    body = body.rstrip()
    body = body.removesuffix(" differ")
    if body.startswith('"'):
        first, rest = _take_quoted(body)
        rest = rest.lstrip()
        if rest.startswith("and "):
            rest = rest[len("and "):].lstrip()
        second, _ = _take_quoted(rest)
        return first, second
    occurrences = []
    start = 0
    while True:
        index = body.find(" and ", start)
        if index < 0:
            break
        occurrences.append(index)
        start = index + 1
    if not occurrences:
        raise ValueError(f"cannot parse Binary files header: {body!r}")
    candidates = []
    for index in occurrences:
        left, right = body[:index], body[index + len(" and "):]
        if left.startswith("a/") and right.startswith("b/") and left[2:] == right[2:]:
            candidates.append((left, right))
    if len(candidates) == 1:
        return candidates[0]
    if len(occurrences) == 1:
        index = occurrences[0]
        return body[:index], body[index + len(" and "):]
    raise ValueError(f"ambiguous Binary files header: {body!r}")


def parse_patch(patch: str) -> list[PatchEntry]:
    """把 unified diff 解析成 `PatchEntry` 列表。

    理解朴素 ``---`` / ``+++`` 形式与 Git 扩展头（``new file mode``、
    ``deleted file mode``、``rename`` / ``copy``、``old mode`` / ``new mode``、
    binary）。hunk 正文按声明行数消耗：内容行即使长得像头（例如被删除的
    ``-- foo``）也不会被误判成新的文件段。
    """
    if not isinstance(patch, str) or not patch.strip():
        return []
    entries: list[PatchEntry] = []
    cur: dict | None = None
    old_remaining = new_remaining = 0

    def flush() -> None:
        nonlocal cur
        if cur is None:
            return
        kind = cur.get("kind")
        raw_old = cur.get("raw_old", _ABSENT)
        raw_new = cur.get("raw_new", _ABSENT)
        meta_old = cur.get("meta_old", _ABSENT)
        meta_new = cur.get("meta_new", _ABSENT)
        git_raw = cur.get("git_raw")
        if (
            raw_old is _ABSENT
            and raw_new is _ABSENT
            and meta_old is _ABSENT
            and meta_new is _ABSENT
            and not kind
            and git_raw is None
        ):
            cur = None
            return
        if kind in ("rename", "copy"):
            # rename/copy 元数据已是仓库相对路径；后面跟 hunk 时，它的 ---/+++
            # 头描述同一文件：既不拆条目，也不覆盖元数据路径。
            old = None if meta_old is _ABSENT else meta_old
            new = None if meta_new is _ABSENT else meta_new
        else:
            git_old = git_new = _ABSENT
            if git_raw is not None and (raw_old is _ABSENT or raw_new is _ABSENT):
                git_old, git_new = _split_git_diff_paths(git_raw)
            old = (
                raw_old
                if raw_old is not _ABSENT
                else (meta_old if meta_old is not _ABSENT else git_old)
            )
            new = (
                raw_new
                if raw_new is not _ABSENT
                else (meta_new if meta_new is not _ABSENT else git_new)
            )
            old = None if old is _ABSENT else old
            new = None if new is _ABSENT else new
            if kind is None:
                if old is None:
                    kind = "create"
                elif new is None:
                    kind = "delete"
                else:
                    kind = "modify"
        entries.append(PatchEntry(old, new, kind, cur.get("mode")))
        cur = None

    for line in patch.splitlines():
        if cur is not None and cur.get("binary_body"):
            if line.startswith("diff --git "):
                cur["binary_body"] = False
            else:
                continue
        if old_remaining > 0 or new_remaining > 0:
            if line.startswith("\\"):  # "\ No newline at end of file"
                continue
            if line.startswith("+"):
                new_remaining -= 1
                continue
            if line.startswith("-"):
                old_remaining -= 1
                continue
            if line.startswith(" ") or line == "":
                old_remaining -= 1
                new_remaining -= 1
                continue
            # 行数不合法：落回头部解析。

        hunk = _HUNK_RE.match(line)
        if hunk:
            old_remaining = int(hunk.group(2)) if hunk.group(2) is not None else 1
            new_remaining = int(hunk.group(4)) if hunk.group(4) is not None else 1
            continue
        if line.startswith("diff --git "):
            flush()
            cur = {}
            cur["git_raw"] = line[len("diff --git "):]
            continue
        if line.startswith("--- "):
            if cur is not None and ("raw_old" in cur or "raw_new" in cur):
                flush()
            if cur is None:
                cur = {}
            raw = _header_path(line[4:])
            cur["raw_old"] = None if raw == "/dev/null" else raw
            continue
        if line.startswith("+++ "):
            if cur is None:
                cur = {}
            raw = _header_path(line[4:])
            cur["raw_new"] = None if raw == "/dev/null" else raw
            continue
        extended = next(
            (
                (prefix.strip(), line[len(prefix):].strip())
                for prefix in ("new file mode ", "deleted file mode ", "old mode ", "new mode ")
                if line.startswith(prefix)
            ),
            None,
        )
        if extended is not None:
            # 拼接的 diff 可能省掉 "diff --git"：完整 ---/+++ 段后的扩展头开启新条目。
            if cur is not None and ("raw_old" in cur or "raw_new" in cur):
                flush()
            if cur is None:
                cur = {}
            key, value = extended
            if key == "new file mode":
                cur["mode"] = value
                cur["kind"] = cur.get("kind") or "create"
            elif key == "deleted file mode":
                cur["mode"] = value
                cur["kind"] = "delete"
            elif key == "old mode":
                cur["kind"] = cur.get("kind") or "mode"
            else:  # "new mode"
                cur["mode"] = value
                cur["kind"] = cur.get("kind") or "mode"
            continue
        if line.startswith("rename from "):
            if cur is None:
                cur = {}
            cur["meta_old"], cur["kind"] = _meta_path(line[len("rename from "):]), "rename"
            continue
        if line.startswith("rename to "):
            if cur is None:
                cur = {}
            cur["meta_new"], cur["kind"] = _meta_path(line[len("rename to "):]), "rename"
            continue
        if line.startswith("copy from "):
            if cur is None:
                cur = {}
            cur["meta_old"], cur["kind"] = _meta_path(line[len("copy from "):]), "copy"
            continue
        if line.startswith("copy to "):
            if cur is None:
                cur = {}
            cur["meta_new"], cur["kind"] = _meta_path(line[len("copy to "):]), "copy"
            continue
        if line.startswith("GIT binary patch"):
            if cur is None:
                cur = {}
            cur["kind"] = "binary"
            cur["binary_body"] = True
            continue
        if line.startswith("Binary files "):
            if cur is None:
                cur = {}
            first, second = _split_binary_paths(line[len("Binary files "):])
            cur["raw_old"], cur["raw_new"], cur["kind"] = first, second, "binary"
            flush()
            continue
    flush()
    return entries


def patch_real_path(header: str) -> str:
    """补丁头路径在 ``patch -p1`` 下的真实目标。

    与 ``patch -p1`` 同语义：绝对路径、Windows 盘符与任何 ``..`` 组件在剥离之前
    就拒绝；然后去掉第一段（Git diff 的 ``a/`` / ``b/``，或任意其它前缀）。
    空结果同样拒绝。
    """
    if not isinstance(header, str) or not header.strip():
        raise ValueError(f"unsafe patch path: {header!r} (empty)")
    path = header.strip()
    if path.startswith('"'):
        path = _unquote_c(path)
    if path.startswith("/") or _DRIVE_RE.match(path):
        raise ValueError(f"unsafe patch path: {header!r} (absolute or drive path)")
    parts = path.split("/")
    if any(part == ".." for part in parts):
        raise ValueError(f"unsafe patch path: {header!r} (contains '..')")
    # patch -p1 先去掉第一段；只有剩余部分才折叠空段 / "."（"./x" -> "x"）。
    remainder = [part for part in parts[1:] if part not in ("", ".")]
    if not remainder:
        raise ValueError(f"unsafe patch path: {header!r} (nothing left after -p1 strip)")
    real = "/".join(remainder)
    # 复查 -p1 之后的结果：``a/C:/x`` 会剥成盘符路径。
    if _DRIVE_RE.match(real):
        raise ValueError(f"unsafe patch path: {header!r} (drive path after -p1 strip)")
    return real


def patch_target_paths(patch: str) -> list[str]:
    """``patch`` 的真实目标路径（旧端 + 新端，``/dev/null`` 丢弃）。

    rename/copy 元数据路径已是仓库相对路径，原样校验；unified diff 头路径走
    ``-p1`` 剥离。
    """
    targets: list[str] = []
    for entry in parse_patch(patch):
        normalize = check_rel_path if entry.kind in ("rename", "copy") else patch_real_path
        for raw in (entry.old_path, entry.new_path):
            if raw is None:
                continue
            rel = normalize(raw)
            if rel not in targets:
                targets.append(rel)
    return targets


def check_rel_path(rel: str) -> str:
    """校验一个已是根相对路径的字符串（此处不再剥离 ``-p1``）。

    拒绝空串、绝对路径、Windows 盘符与任何 ``..`` 组件；返回规范化的 ``a/b`` 形式。
    """
    if not isinstance(rel, str) or not rel.strip():
        raise ValueError(f"unsafe relative path: {rel!r} (empty)")
    path = rel.strip()
    if path.startswith("/") or _DRIVE_RE.match(path):
        raise ValueError(f"unsafe relative path: {rel!r} (absolute or drive path)")
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ValueError(f"unsafe relative path: {rel!r} (contains '..')")
    if not parts:
        raise ValueError(f"unsafe relative path: {rel!r} (empty)")
    return "/".join(parts)
