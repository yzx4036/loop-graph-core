# 16 决策原语：JEV 兼容（#42 · 迭代 22）
> 适用版本：0.4 开发线（`0.4.0.dev0`）；版本状态见 [README](../README.md#版本状态)。


> 目标：轻量、开源、零依赖的决策原语，用于「简易针对性决策」（路由 / 分诊 / go-no-go）。
> 接口按 JEV `jev_evaluate` 的文档化语义：`state` + `questions`（choice / noul / score）→ 概率 + 置信度，不产出文字。
> 原 JEV 插件不在本机，本模块是独立实现，不依赖它。

## API（`decision.py`）

```python
class DecisionError(ValueError): ...

@dataclass(frozen=True)
class Question:
    key: str
    kind: Literal["choice", "noul", "score"]
    instructions: str = ""
    options: tuple[str, ...] = ()                       # choice 必填；noul 固定 yes/no
    criteria: Mapping[str, str] = field(default_factory=dict)  # option -> 语义说明
    scale: tuple[float, float] = (0.0, 1.0)              # score 取值范围

@dataclass(frozen=True)
class Decision:
    results: Mapping[str, Mapping[str, float]]          # choice/noul: option -> 概率（和≈1）；score: {"value": x}
    confidence: Mapping[str, float]                     # 每题 0..1
    def best(self, key: str) -> tuple[str, float]

class DecisionModel(Protocol):
    def evaluate(self, state: str, questions: Sequence[Question]) -> Decision: ...

class HeuristicDecision:
    """确定性、无模型：state 与 option/criteria 的词面重叠打分 + 平滑归一化。"""

class LLMDecision:
    """用 ChatLLM：严格 JSON 输出，解析后校验归一化；坏输出 → DecisionError（原文脱敏限长）。"""
    def __init__(self, llm: ChatLLM, *, json_mode: bool = True)

def evaluate(state: str, questions: Sequence[Question], model: DecisionModel | None = None) -> Decision
```

## 语义

- `noul`：选项固定 `("yes", "no")`，不得传 options。
- `choice`：至少 2 个选项；重复选项报错。
- `score`：结果 `{"value": x}`，x 落在 `scale` 内；confidence = 1 - 到区间中点的归一化距离（或 1.0，实现取一种并写清）。
- 概率：非负、总和 > 0；在容差内归一化到 1，超出容差报错（不静默）。
- `best`：概率最高的选项（并列取先声明者）。
- 问题列表：key 必须唯一且非空；空列表 → 空 Decision。
- 校验与错误消息带问题 key；不包含 LLM 原始响应全文（摘要经 `redact_secrets` 限长）。

## 确定性

`HeuristicDecision` 同输入恒得同输出；不读时间、随机数、环境变量。

## 测试矩阵（`tests/test_decision.py`）

| 用例 | 判据 |
|---|---|
| noul 概率和 1、选项 yes/no | 通过 |
| choice 按 criteria/state 重叠打分、和为 1、确定性 | 两次调用相等 |
| score 落在 scale 内、边界值 | 0 / 0.5 / 1.0 |
| LLMDecision fake 合法 JSON | 解析并归一化 |
| 坏 JSON / 缺 key / 非法 option / 概率越界 / 全零 | DecisionError，含 key，不含原文标记 |
| 空问题列表 | 空 Decision |
| 重复 key / choice 单选项 / noul 带 options / 非法 scale | 构造期 DecisionError |
| best() | 最大值与并列语义 |
