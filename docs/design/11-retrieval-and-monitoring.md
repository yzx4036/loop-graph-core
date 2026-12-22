# 11 迭代 10：上下文检索原语（#11）与采样监控原语（#12）
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 目标：给下游两类通用骨架 —— 「把项目上下文安全地喂给 LLM」与「长驻会话多次采样 + 前后对比 + 阈值判定」。
> 具体 RAG / profiler 留在下游（issue 非目标）。

## A. #11 上下文检索（`context.py`）

### API

```python
@dataclass(frozen=True)
class Match:
    file: str          # 相对 root 的 POSIX 路径
    line: int          # 1-based
    text: str
    def to_dict(self) -> dict[str, Any]: ...

@dataclass(frozen=True)
class Snippet:
    file: str
    line: int                  # 目标行（1-based）
    text: str                  # 目标行原文
    snippet: str               # 带上下文窗口的片段（目标行附近保留）
    truncated: bool
    def to_dict(self) -> dict[str, Any]: ...

def search_files(
    root: str | Path,
    keyword: str,
    *,
    include: Sequence[str] = ("*.py", "*.md", "*.txt", "*.json", "*.toml", "*.yaml", "*.yml"),
    limit: int = 50,
    max_file_bytes: int = 1_000_000,
) -> list[Match]

def read_snippet(
    root: str | Path, rel_path: str, line: int, *,
    before: int = 3, after: int = 3, max_chars: int = 4096,
) -> Snippet

class DocIndex:
    def __init__(self, root: str | Path) -> None
    def sections(self) -> list[str]              # markdown 标题路径（如 "## 3. 会话 > ### 3.2"）
    def section(self, title: str) -> str | None  # 按标题（子串，大小写不敏感）取段落正文
    def search(self, keyword: str, *, limit: int = 20) -> list[Match]  # 段落级命中
```

### 语义要点

- **路径约束**：所有 `rel_path` 必须是 root 下的安全相对路径（拒绝绝对路径、`..` 逃逸、盘符/UNC）；复用仓内既有安全路径工具（`toolkit/repo` 或 store 中的实现），没有就本模块实现 `_safe_relative`。
- **读取防爆**：文件 > `max_file_bytes` 或含 NUL 字节（二进制）→ 跳过；符号链接按 `.is_file()` 实际目标读，但解析后的路径仍必须落在 root 内（`resolve()` 后 `relative_to(root.resolve())` 复检）。
- **截断策略**：`read_snippet` 超 `max_chars` 时**优先保留目标行附近**（以目标行为中心对称收缩），不是简单截头；`truncated=True`。
- **统一返回结构**：`{file, line, text, snippet, truncated}`。
- 只看文本文件，编码 `utf-8 errors="replace"`；不执行任何命令。

### 测试矩阵

| 用例 | 判据 |
|---|---|
| 关键词检索 | 跨文件命中，行号正确，超过 limit 截断 |
| 大文件 / 二进制跳过 | 各一例 |
| 截断保留目标行附近 | 目标行在窗口内且片段 ≤ max_chars |
| `../` 逃逸、绝对路径、盘符路径 | 全部拒绝（PathEscapeError/ValueError） |
| 符号链接指向 root 外 | 拒绝 |
| 文档索引 | 按标题取段落、关键词命中段落 |
| 统一结构 | `to_dict()` 键集固定 |

## B. #12 采样与监控（`monitor.py`）

### API

```python
@dataclass(frozen=True)
class SamplingConfig:
    interval_s: float = 1.0
    max_samples: int = 60
    max_duration_s: float | None = None
    snapshot_dir: str | Path | None = None   # 给定则每次采样落盘 JSON

@dataclass(frozen=True)
class Snapshot:
    index: int
    at: str                    # Clock 时间 ISO
    metrics: Mapping[str, float]
    def to_dict(self) -> dict[str, Any]: ...

@dataclass(frozen=True)
class MetricDelta:
    metric: str
    before: float
    after: float
    delta: float
    def to_dict(self) -> dict[str, Any]: ...

@dataclass(frozen=True)
class Verdict:
    leak: bool
    reasons: tuple[str, ...]
    def to_dict(self) -> dict[str, Any]: ...

class SamplingSession:
    def __init__(self, sampler: Callable[[], Mapping[str, float]], *,
                 config: SamplingConfig = SamplingConfig(),
                 clock: Clock | None = None,
                 sleeper: Callable[[float], None] | None = None)
    def start(self) -> None
    def sample(self) -> Snapshot                 # 一次采样（不睡眠）
    def run(self) -> list[Snapshot]              # start + 循环 sample（间隔用 sleeper）
    def stop(self) -> list[Snapshot]
    @property
    def snapshots(self) -> tuple[Snapshot, ...]

def diff_snapshots(before: Snapshot, after: Snapshot) -> list[MetricDelta]

@dataclass(frozen=True)
class ThresholdRule:
    max_value: float | None = None       # 绝对值上限
    max_growth: float | None = None      # 相邻两次最大增长
    monotonic_growth: int = 0            # 连续增长 N 次判泄漏（0 = 不判）

def judge(snapshots: Sequence[Snapshot], rules: Mapping[str, ThresholdRule]) -> Verdict
```

### 语义要点

- 采样器由调用方注入（测试用 fake：单调增长 / 平稳），框架不实现 Unity Profiler / tracemalloc。
- 时间：时间戳与时长上限都走注入 `Clock`；间隔睡眠用注入 `sleeper`（测试零真实等待）。
- 上限：`max_samples` / `max_duration_s` 到达后**正常收尾**（不抛异常），返回已采快照。
- 落盘：`snapshot_dir` 给定时每次采样写 `NNN.json`（index 递增、可读回），便于 artifacts 归档。
- 判定：`judge` 返回结构化 `Verdict`（`leak` + 逐条原因文本，含 metric 名与实际读数），阈值可配置、边界值有测试。
- 错误：采样器异常 → `SamplingError`（含 index 与 metric 上下文，不吞异常）。

### 测试矩阵

| 用例 | 判据 |
|---|---|
| 单调增长 fake → 判泄漏 | `monotonic_growth` 命中，原因含 metric |
| 平稳 fake → 判正常 | `leak=False` |
| 阈值边界 | 恰好等于阈值（不判）/ 超 0.001（判） |
| max_samples / max_duration | 正常收尾，快照数正确 |
| 快照落盘 + diff | 文件可读回，delta 正确 |
| 采样器异常 | `SamplingError` 带上下文 |
| Clock/sleeper 注入 | 无真实 sleep、时间可复现 |

## 非目标

- 不做向量库 / RAG / embedding（#11）。
- 不做具体 profiler（Unity Profiler / tracemalloc / Godot profiler 在下游，#12）。
