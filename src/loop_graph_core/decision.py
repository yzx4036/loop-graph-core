"""决策原语：JEV 兼容的「简易针对性决策」（路由 / 分诊 / go-no-go）。

接口按 JEV `jev_evaluate` 的文档化语义：`state` + `questions`（choice / noul /
score）→ 概率 + 置信度，不产出文字。原 JEV 插件不在本机，这里是独立实现，
不依赖它。

- `Question` / `Decision`：不可变数据载体；`Question` 在构造期校验自身声明。
- `DecisionModel`：后端协议（`evaluate(state, questions) -> Decision`）。
- `HeuristicDecision`：确定性词面后端：state 与选项 / criteria 的重叠打分 +
  平滑归一化；不读时间、随机数或环境变量。
- `LLMDecision`：用 `ChatLLM` 出严格 JSON，解析后校验归一化；坏输出统一
  `DecisionError`（消息带问题 key，模型文本只以脱敏限长摘要出现）。
- `evaluate()`：便捷入口，`model` 缺省为启发式后端。

置信度口径（两个后端一致）：

- choice / noul：`1 - H(p) / ln(n)`（均匀分布 0，独大 1）；
- score：`1 - |x - 中点| / 半程`（区间中点 1，端点 0）。

概率口径：非负、有限、总和 > 0；与 1 的偏差在 `PROBABILITY_TOLERANCE` 内才
归一化，超出容差报错（不静默）。
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from .errors import ConfigFailure
from .llm import ChatLLM
from .redact import redact_secrets

#: 合法的题型。
QUESTION_KINDS: tuple[str, ...] = ("choice", "noul", "score")
#: noul 题的固定选项（声明时不得再传 options）。
NOUL_OPTIONS: tuple[str, ...] = ("yes", "no")
#: 概率和与 1 的允许偏差；超出即报错，不再静默归一。
PROBABILITY_TOLERANCE = 1e-6
#: 写进错误消息的模型文本摘要上限（先脱敏再截断）。
MAX_ERROR_SUMMARY = 200
#: 启发式打分的平滑项：保证没有词面重叠时也有非零概率。
_SMOOTHING = 1.0
#: 拉丁词与中文片段的切分规则（确定性，不依赖分词库）。
_WORD_RE = re.compile(r"[a-z0-9]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")

#: LLM 后端的 system 提示：`[decision]` 标签同时供 MockChatLLM 之类的 mock 查表。
_SYSTEM_PROMPT = (
    "[decision] 你是决策打分器：只输出一个 JSON 对象，不要任何解释。"
    "对象的键是问题 key：choice / noul 的值是「选项 -> 概率」对象（非负、和为 1），"
    'score 的值是 {"value": 数字}（落在给定 scale 内）。'
)


class DecisionError(ValueError, ConfigFailure):
    """决策原语的统一错误：问题声明、概率与 LLM 输出形状的校验失败。

    归入 `ConfigFailure`：错误都源于无效的声明 / 参数 / 模型输出契约，
    而不是 transport 或存储失败；旧的 `except ValueError` 写法继续有效。
    """


def _summary(text: str) -> str:
    """模型输出片段进错误消息前的摘要：脱敏 + 限长（绝不带出原文全文）。"""
    return redact_secrets(str(text), limit=MAX_ERROR_SUMMARY)


def _clamp01(value: float) -> float:
    """把数值夹到 [0, 1]（浮点误差可能让置信度略微越界）。"""
    return max(0.0, min(1.0, value))


@dataclass(frozen=True)
class Question:
    """一道决策问题（不可变）。

    - `choice`：`options` 至少两个且互不重复；`criteria` 给选项的语义说明；
    - `noul`：yes/no 判断题，`options` 必须留空（固定 `("yes", "no")`）；
    - `score`：连续取值，`scale=(low, high)` 为闭区间（要求 low < high）。

    `key` 必须非空；同一问题列表内的唯一性由 evaluate 入口校验（单个
    Question 看不到兄弟元素）。
    """

    key: str
    kind: Literal["choice", "noul", "score"]
    instructions: str = ""
    options: tuple[str, ...] = ()
    criteria: Mapping[str, str] = field(default_factory=dict)
    scale: tuple[float, float] = (0.0, 1.0)

    def __post_init__(self) -> None:
        if not isinstance(self.key, str) or not self.key.strip():
            raise DecisionError(f"问题 key 必须是非空字符串：{self.key!r}")
        if self.kind not in QUESTION_KINDS:
            raise DecisionError(
                f"问题 {self.key!r} 的 kind 非法：{self.kind!r}（合法值 {QUESTION_KINDS}）"
            )
        if not isinstance(self.options, tuple):
            raise DecisionError(
                f"问题 {self.key!r} 的 options 必须是 tuple：{type(self.options).__name__}"
            )
        if self.kind == "noul":
            if self.options:
                raise DecisionError(
                    f"问题 {self.key!r} 是 noul，选项固定 {NOUL_OPTIONS}，"
                    f"不得传 options：{self.options!r}"
                )
        elif self.kind == "choice":
            if len(self.options) < 2:
                raise DecisionError(
                    f"问题 {self.key!r} 是 choice，至少需要 2 个选项：{self.options!r}"
                )
            if any(not isinstance(option, str) or not option.strip() for option in self.options):
                raise DecisionError(
                    f"问题 {self.key!r} 的选项必须是非空字符串：{self.options!r}"
                )
            if len(set(self.options)) != len(self.options):
                raise DecisionError(f"问题 {self.key!r} 的选项重复：{self.options!r}")
        else:
            _checked_scale(self.key, self.scale)
        if not isinstance(self.criteria, Mapping):
            raise DecisionError(
                f"问题 {self.key!r} 的 criteria 必须是映射：{type(self.criteria).__name__}"
            )


def _question_options(question: Question) -> tuple[str, ...]:
    """题目实际参与打分的选项：noul 固定 yes/no，其余用声明值。"""
    return NOUL_OPTIONS if question.kind == "noul" else question.options


def _checked_scale(key: str, scale: Any) -> tuple[float, float]:
    """校验 score 题的 scale：二元组、有限数字、low < high。"""
    if not isinstance(scale, tuple) or len(scale) != 2:
        raise DecisionError(
            f"问题 {key!r} 的 scale 必须是 (low, high) 二元组：{_summary(repr(scale))}"
        )
    low, high = scale
    low_value, high_value = _finite_bound(low), _finite_bound(high)
    if low_value is None or high_value is None:
        raise DecisionError(
            f"问题 {key!r} 的 scale 边界必须是有限数字：{_summary(repr(scale))}"
        )
    if not low_value < high_value:
        raise DecisionError(f"问题 {key!r} 的 scale 必须 low < high：{_summary(repr(scale))}")
    return low_value, high_value


def _finite_float(value: float) -> float | None:
    """安全转成有限浮点数：超大整数溢出（OverflowError）时返回 None。

    `int` 按数值塔规则可直接传入（PEP 484）。
    """
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _finite_bound(value: Any) -> float | None:
    """scale 边界：只接受非 bool 的有限数字（超大整数返回 None）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return _finite_float(value)


@dataclass(frozen=True)
class Decision:
    """一次决策的产物：每题的结果与置信度（0..1）。

    `results`：choice / noul 是「选项 -> 概率」（和≈1），score 是 `{"value": x}`。
    """

    results: Mapping[str, Mapping[str, float]]
    confidence: Mapping[str, float]

    def best(self, key: str) -> tuple[str, float]:
        """概率最高的选项及其概率；并列取先声明者。score 题返回 `("value", x)`。

        「先声明」以 results 的插入顺序为准：两个内置后端都按 Question 声明的
        选项顺序构建映射，因此并列语义与声明顺序一致。
        """
        if key not in self.results:
            raise DecisionError(f"未知问题 key：{key!r}")
        items = list(self.results[key].items())
        if not items:
            raise DecisionError(f"问题 {key!r} 没有可比较的结果")
        best_name, best_value = items[0]
        for name, value in items[1:]:
            if value > best_value:
                best_name, best_value = name, value
        return best_name, best_value


class DecisionModel(Protocol):
    """决策后端协议：输入 state 与问题列表，输出 Decision。"""

    def evaluate(self, state: str, questions: Sequence[Question]) -> Decision: ...


def _validated_questions(questions: Sequence[Question]) -> tuple[Question, ...]:
    """固定为元组并校验列表级约束：元素都是 Question、key 唯一。"""
    items = tuple(questions)
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, Question):
            raise DecisionError(f"questions 里混入了非 Question 元素：{_summary(repr(item))}")
        if item.key in seen:
            raise DecisionError(f"重复的问题 key：{item.key!r}")
        seen.add(item.key)
    return items


def _tokens(text: str) -> set[str]:
    """确定性的词面切分：拉丁词按字母数字串，中文按单字 / 字二元组。"""
    lowered = text.casefold()
    tokens = set(_WORD_RE.findall(lowered))
    for run in _CJK_RE.findall(lowered):
        if len(run) == 1:
            tokens.add(run)
        else:
            tokens.update(run[index : index + 2] for index in range(len(run) - 1))
    return tokens


def _normalized_scores(key: str, raw: Mapping[str, float]) -> dict[str, float]:
    """把启发式的非负原始分归一到和为 1（全零报错，不静默）。"""
    total = sum(raw.values())
    if total <= 0:
        raise DecisionError(f"问题 {key!r} 的启发式得分全为零")
    return {option: value / total for option, value in raw.items()}


def _entropy_confidence(probabilities: Mapping[str, float]) -> float:
    """choice / noul 的置信度：1 - 归一化熵（均匀 0，独大 1）。"""
    count = len(probabilities)
    if count <= 1:
        return 1.0
    entropy = -sum(p * math.log(p) for p in probabilities.values() if p > 0)
    return _clamp01(1.0 - entropy / math.log(count))


def _scale_geometry(question: Question) -> tuple[float, float]:
    """数值稳定的 (中点, 半程)：避免直接做和 / 差导致的溢出与下溢。

    - 中点用 `low/2 + high/2`：同号大数与异号大数都不溢出；
    - 半程用 `high/2 - low/2`：同上；
    - 次正规跨度下溢为 0 时退到 ulp，保证置信度公式不除零。
    """
    low, high = float(question.scale[0]), float(question.scale[1])
    middle = low / 2.0 + high / 2.0
    half = high / 2.0 - low / 2.0
    if not half > 0.0:
        half = math.ulp(high) if high > 0.0 else math.ulp(abs(low))
    return middle, half


def _score_confidence(question: Question, value: float) -> float:
    """score 的置信度：1 - 到区间中点的归一化距离（中点 1，端点 0）。"""
    middle, half = _scale_geometry(question)
    return _clamp01(1.0 - abs(value - middle) / half)


def _heuristic_score(question: Question, state_tokens: set[str]) -> float:
    """score 题：state 与 instructions / criteria 的重叠比例映射到 scale。

    没有任何参照文本时取区间中点；重叠比例 ∈ [0, 1]，因此结果总在 scale 内。
    """
    low, high = float(question.scale[0]), float(question.scale[1])
    reference_text = " ".join(
        [question.instructions, *(str(value) for value in question.criteria.values())]
    )
    reference = _tokens(reference_text)
    if not reference:
        return low / 2.0 + high / 2.0
    ratio = len(state_tokens & reference) / len(reference)
    # 数值稳定的凸组合：避免 (high - low) * ratio 在异号大数上溢出。
    value = (1.0 - ratio) * low + ratio * high
    return min(high, max(low, value))


@dataclass(frozen=True)
class HeuristicDecision:
    """确定性启发式后端：state 与选项 / criteria 的词面重叠 + 平滑归一化。

    不读时间、随机数或环境变量：同一输入永远得到同一输出。
    """

    def evaluate(self, state: str, questions: Sequence[Question]) -> Decision:
        validated = _validated_questions(questions)
        state_tokens = _tokens(str(state))
        results: dict[str, dict[str, float]] = {}
        confidence: dict[str, float] = {}
        for question in validated:
            if question.kind == "score":
                value = _heuristic_score(question, state_tokens)
                results[question.key] = {"value": value}
                confidence[question.key] = _score_confidence(question, value)
                continue
            raw = {
                option: _SMOOTHING
                + len(state_tokens & _tokens(f"{option} {question.criteria.get(option, '')}"))
                for option in _question_options(question)
            }
            probabilities = _normalized_scores(question.key, raw)
            results[question.key] = probabilities
            confidence[question.key] = _entropy_confidence(probabilities)
        return Decision(results=results, confidence=confidence)


def _as_probability(value: Any, key: str, name: str) -> float:
    """单个概率值：非 bool 的数字、有限、非负。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DecisionError(f"问题 {key!r} 的概率不是数字（{name!r}）：{_summary(repr(value))}")
    number = _finite_float(value)
    if number is None:
        raise DecisionError(f"问题 {key!r} 的概率无法表示为有限浮点数（{name!r}）")
    if number < 0:
        raise DecisionError(f"问题 {key!r} 的概率为负（{name!r}）：{number!r}")
    return number


def _checked_probabilities(key: str, raw: Any, options: tuple[str, ...]) -> dict[str, float]:
    """校验 LLM 给的概率表：选项恰好匹配、非负有限、和在容差内为 1，再归一化。"""
    if not isinstance(raw, Mapping):
        raise DecisionError(f"问题 {key!r} 的概率必须是对象：{_summary(repr(raw))}")
    actual = tuple(raw)
    if set(actual) != set(options):
        raise DecisionError(
            f"问题 {key!r} 的选项不匹配：期望 {options!r}，实际 {_summary(repr(actual))}"
        )
    values = {option: _as_probability(raw[option], key, option) for option in options}
    total = sum(values.values())
    if total <= 0:
        raise DecisionError(f"问题 {key!r} 的概率全为零")
    if abs(total - 1.0) > PROBABILITY_TOLERANCE:
        raise DecisionError(
            f"问题 {key!r} 的概率和 {total:.6f} 超出容差"
            f"（需≈1，容差 {PROBABILITY_TOLERANCE}）"
        )
    return {option: value / total for option, value in values.items()}


def _score_value(question: Question, item: Any) -> float:
    """score 题的输出：数字或 {"value": 数字}，必须落在 scale 闭区间内。"""
    if isinstance(item, Mapping):
        if set(item) != {"value"}:
            raise DecisionError(
                f"问题 {question.key!r} 的 score 结果必须是 {{\"value\": 数字}}："
                f"{_summary(repr(dict(item)))}"
            )
        raw = item["value"]
    else:
        raw = item
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise DecisionError(f"问题 {question.key!r} 的 score 值不是数字：{_summary(repr(raw))}")
    value = _finite_float(raw)
    if value is None:
        raise DecisionError(f"问题 {question.key!r} 的 score 值无法表示为有限浮点数")
    low, high = float(question.scale[0]), float(question.scale[1])
    if not low <= value <= high:
        raise DecisionError(
            f"问题 {question.key!r} 的 score 值越界：{value!r} 不在 [{low}, {high}]"
        )
    return value


def _question_payload(question: Question) -> dict[str, Any]:
    """一个问题的 wire 形状：只带后端需要的字段。"""
    payload: dict[str, Any] = {
        "key": question.key,
        "kind": question.kind,
        "instructions": question.instructions,
    }
    if question.kind == "score":
        payload["scale"] = list(question.scale)
    else:
        payload["options"] = list(_question_options(question))
    if question.criteria:
        payload["criteria"] = dict(question.criteria)
    return payload


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """json object_pairs_hook：重复键直接报错（默认会静默取后者）。"""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"重复的 JSON 键：{key!r}")
        result[key] = value
    return result


def _safe_error(message: str) -> DecisionError:
    """构造与原始异常完全脱离的 DecisionError：清掉 __cause__ 与 __context__。"""
    error = DecisionError(message)
    error.__cause__ = None
    error.__context__ = None
    return error


def _parse_payload(raw: str, keys: tuple[str, ...]) -> dict[str, Any]:
    """严格解析完整响应：顶层必须是对象，拒绝围栏 / 额外文字 / 数组 / 重复键。

    失败时消息只含问题 key 与解析器定位信息（脱敏限长）；且 DecisionError 在
    except 块之外抛出，异常链上无法找回模型原文。
    """
    text = (raw or "").strip()
    payload: Any = None
    problem: str | None = None
    try:
        payload = json.loads(text, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as exc:
        # JSONDecodeError、重复键、超长整数字面量（ValueError）与超深嵌套
        # （RecursionError）都落在这里，统一转成 DecisionError。
        problem = (
            f"决策输出不是合法 JSON 对象（问题 key {_summary(repr(keys))}）："
            f"{_summary(str(exc) or type(exc).__name__)}"
        )
    if problem is not None:
        raise _safe_error(problem)
    if not isinstance(payload, dict):
        raise _safe_error(
            f"决策输出顶层必须是对象（问题 key {_summary(repr(keys))}），"
            f"实际 {type(payload).__name__}"
        )
    return payload


def _decision_from_payload(
    payload: Mapping[str, Any], questions: tuple[Question, ...]
) -> Decision:
    """校验模型给的结果表并组装 Decision；任何形状偏差都带 key 报错。"""
    expected = {question.key for question in questions}
    extra = set(payload) - expected
    if extra:
        raise DecisionError(
            f"决策输出包含未知问题 key：{_summary(repr(sorted(map(str, extra))))}"
        )
    results: dict[str, dict[str, float]] = {}
    confidence: dict[str, float] = {}
    for question in questions:
        if question.key not in payload:
            raise DecisionError(f"决策输出缺少问题 key：{question.key!r}")
        item = payload[question.key]
        if question.kind == "score":
            value = _score_value(question, item)
            results[question.key] = {"value": value}
            confidence[question.key] = _score_confidence(question, value)
        else:
            probabilities = _checked_probabilities(
                question.key, item, _question_options(question)
            )
            results[question.key] = probabilities
            confidence[question.key] = _entropy_confidence(probabilities)
    return Decision(results=results, confidence=confidence)


class LLMDecision:
    """用 ChatLLM 做决策：严格 JSON 输出，解析后校验归一化。

    完整响应必须是一个 JSON 对象：Markdown 围栏、额外解释文字、顶层数组与
    重复键一律拒绝。坏输出（非法 JSON、缺 / 多 key、非法选项、概率越界或
    全零、score 越界）统一抛 `DecisionError`：消息带问题 key，模型文本只以
    脱敏限长摘要出现。
    """

    def __init__(self, llm: ChatLLM, *, json_mode: bool = True) -> None:
        self._llm = llm
        self._json_mode = json_mode

    def evaluate(self, state: str, questions: Sequence[Question]) -> Decision:
        validated = _validated_questions(questions)
        if not validated:
            return Decision(results={}, confidence={})
        user = json.dumps(
            {
                "state": state,
                "questions": [_question_payload(question) for question in validated],
            },
            ensure_ascii=False,
        )
        raw = self._llm.complete(_SYSTEM_PROMPT, user, json_mode=self._json_mode)
        keys = tuple(question.key for question in validated)
        return _decision_from_payload(_parse_payload(raw, keys), validated)


def evaluate(
    state: str,
    questions: Sequence[Question],
    model: DecisionModel | None = None,
) -> Decision:
    """便捷入口：用给定后端（缺省 `HeuristicDecision`）对问题列表做一次决策。"""
    backend: DecisionModel = HeuristicDecision() if model is None else model
    return backend.evaluate(state, questions)
