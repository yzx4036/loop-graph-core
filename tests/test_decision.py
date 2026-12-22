"""决策原语（#42）：题型语义、确定性启发式、LLM 坏输出校验、边界与并列语义。"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import FrozenInstanceError

import pytest

from loop_graph_core.decision import (
    DecisionError,
    HeuristicDecision,
    LLMDecision,
    Question,
    evaluate,
)
from loop_graph_core.llm import MockChatLLM

#: 伪造的凭据形态：既验证「错误不回显原文」，也验证摘要会先脱敏。
RAW_MARKER = "sk-0123456789abcdefghijklmn"


class FakeChatLLM:
    """按脚本返回固定文本、并记录调用的假 ChatLLM。"""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.calls: list[tuple[str, str, bool]] = []

    def complete(self, system: str, user: str, *, json_mode: bool = False) -> str:
        self.calls.append((system, user, json_mode))
        return self.reply


def _noul(key: str = "q") -> Question:
    return Question(key=key, kind="noul")


def _exception_chain(error: BaseException) -> list[BaseException]:
    """沿 __cause__ / __context__ 收集整条异常链（去重）。"""
    chain: list[BaseException] = []
    stack = [error]
    while stack:
        current = stack.pop()
        if any(current is seen for seen in chain):
            continue
        chain.append(current)
        stack.extend(
            linked
            for linked in (current.__cause__, current.__context__)
            if linked is not None
        )
    return chain


# --------------------------------------------------------------------------- #
# 启发式后端
# --------------------------------------------------------------------------- #


def test_noul_uses_yes_no_and_sums_to_one() -> None:
    decision = evaluate("继续，yes", [Question(key="go", kind="noul", instructions="是否继续")])
    assert set(decision.results["go"]) == {"yes", "no"}
    assert sum(decision.results["go"].values()) == pytest.approx(1.0)
    assert 0.0 <= decision.confidence["go"] <= 1.0


def test_choice_overlap_scoring_is_deterministic() -> None:
    question = Question(
        key="route",
        kind="choice",
        options=("code", "write"),
        criteria={"code": "修复代码 bug", "write": "撰写文章文档"},
    )
    backend = HeuristicDecision()
    first = backend.evaluate("需要修复代码 bug 并跑测试", [question])
    second = backend.evaluate("需要修复代码 bug 并跑测试", [question])
    assert first == second
    probabilities = first.results["route"]
    assert probabilities["code"] > probabilities["write"]
    assert sum(probabilities.values()) == pytest.approx(1.0)


@pytest.mark.parametrize(("state", "expected"), [("", 0.0), ("alpha", 0.5), ("alpha beta", 1.0)])
def test_heuristic_score_boundaries(state: str, expected: float) -> None:
    question = Question(key="s", kind="score", instructions="alpha beta")
    value = evaluate(state, [question]).results["s"]["value"]
    assert value == pytest.approx(expected)


@pytest.mark.parametrize(
    ("state", "expected_value", "expected_confidence"),
    [("", 0.0, 0.0), ("alpha", 0.5, 1.0), ("alpha beta", 1.0, 0.0)],
)
def test_heuristic_score_confidence_follows_midpoint(
    state: str, expected_value: float, expected_confidence: float
) -> None:
    decision = evaluate(state, [Question(key="s", kind="score", instructions="alpha beta")])
    assert decision.results["s"]["value"] == pytest.approx(expected_value)
    assert decision.confidence["s"] == pytest.approx(expected_confidence)


def test_heuristic_score_custom_scale() -> None:
    question = Question(key="s", kind="score", scale=(-1.0, 1.0), instructions="alpha beta")
    assert evaluate("", [question]).results["s"]["value"] == pytest.approx(-1.0)
    assert evaluate("alpha", [question]).results["s"]["value"] == pytest.approx(0.0)
    assert evaluate("alpha beta", [question]).results["s"]["value"] == pytest.approx(1.0)


EXTREME_SCALES = [
    pytest.param((1e308, 1.6e308), id="same-sign-huge"),
    pytest.param((-1e308, 1e308), id="opposite-sign-huge"),
    pytest.param((0.0, 5e-324), id="subnormal-tiny"),
]


@pytest.mark.parametrize("scale", EXTREME_SCALES)
def test_heuristic_extreme_scale_stays_finite(scale: tuple[float, float]) -> None:
    """同号大数 / 异号大数 / 次正规跨度：结果有限、落在区间内、置信度合法。"""
    question = Question(key="s", kind="score", scale=scale, instructions="alpha beta")
    low, high = scale
    for state in ("", "alpha", "alpha beta"):
        decision = evaluate(state, [question])
        value = decision.results["s"]["value"]
        confidence = decision.confidence["s"]
        assert math.isfinite(value)
        assert low <= value <= high
        assert math.isfinite(confidence)
        assert 0.0 <= confidence <= 1.0


@pytest.mark.parametrize("scale", EXTREME_SCALES)
def test_llm_extreme_scale_stays_finite(scale: tuple[float, float]) -> None:
    """LLM 后端的端点 / 中点同样不溢出、不除零，中点置信度符合声明口径。"""
    low, high = scale
    middle = low / 2.0 + high / 2.0
    for value in (low, middle, high):
        chat = FakeChatLLM(json.dumps({"s": {"value": value}}))
        decision = LLMDecision(chat).evaluate("", [Question(key="s", kind="score", scale=scale)])
        assert decision.results["s"]["value"] == value
        confidence = decision.confidence["s"]
        assert math.isfinite(confidence)
        assert 0.0 <= confidence <= 1.0
    chat = FakeChatLLM(json.dumps({"s": {"value": middle}}))
    decision = LLMDecision(chat).evaluate("", [Question(key="s", kind="score", scale=scale)])
    assert decision.confidence["s"] == pytest.approx(1.0, abs=1e-9)


# --------------------------------------------------------------------------- #
# LLM 后端：合法输出
# --------------------------------------------------------------------------- #


def test_llm_decision_parses_and_normalizes() -> None:
    reply = json.dumps({"route": {"a": 0.25, "b": 0.75}, "go": {"yes": 1, "no": 0}})
    chat = FakeChatLLM(reply)
    questions = [
        Question(key="route", kind="choice", options=("a", "b")),
        Question(key="go", kind="noul"),
    ]
    decision = LLMDecision(chat).evaluate("state", questions)
    assert decision.results["route"] == {"a": 0.25, "b": 0.75}
    assert decision.results["go"] == {"yes": 1.0, "no": 0.0}
    assert decision.best("route") == ("b", 0.75)
    system, user, json_mode = chat.calls[0]
    assert "[decision]" in system
    assert '"state": "state"' in user
    assert json_mode is True


def test_llm_decision_normalizes_within_tolerance() -> None:
    chat = FakeChatLLM(json.dumps({"q": {"a": 0.5, "b": 0.5000004}}))
    probabilities = LLMDecision(chat).evaluate(
        "", [Question(key="q", kind="choice", options=("a", "b"))]
    ).results["q"]
    total = 0.5 + 0.5000004
    # 断言精度远小于业务容差（1e-6）：删掉归一化、直接返回原值会失败。
    assert probabilities["a"] == pytest.approx(0.5 / total, rel=0.0, abs=1e-12)
    assert probabilities["b"] == pytest.approx(0.5000004 / total, rel=0.0, abs=1e-12)


def test_llm_decision_works_with_mock_chat_llm() -> None:
    chat = MockChatLLM({"decision": {"q": {"yes": 0.75, "no": 0.25}}})
    decision = LLMDecision(chat).evaluate("state", [_noul()])
    assert decision.results["q"] == {"yes": 0.75, "no": 0.25}


def test_llm_decision_deeply_nested_json_is_a_decision_error() -> None:
    """G12：超深嵌套（RecursionError）也转成 DecisionError，不逃出解析器细节。"""
    deep = "[" * 5000 + "]" * 5000
    with pytest.raises(DecisionError):
        LLMDecision(FakeChatLLM(deep)).evaluate("", [_noul()])


def test_llm_json_mode_flag_is_forwarded() -> None:
    chat = FakeChatLLM(json.dumps({"q": {"yes": 0.75, "no": 0.25}}))
    LLMDecision(chat, json_mode=False).evaluate("", [_noul()])
    assert chat.calls[0][2] is False


@pytest.mark.parametrize(
    ("value", "expected_confidence"), [(0.0, 0.0), (0.5, 1.0), (1.0, 0.0)]
)
def test_llm_score_accepts_scale_boundaries(value: float, expected_confidence: float) -> None:
    chat = FakeChatLLM(json.dumps({"s": {"value": value}}))
    decision = LLMDecision(chat).evaluate("", [Question(key="s", kind="score")])
    assert decision.results["s"] == {"value": value}
    assert decision.confidence["s"] == pytest.approx(expected_confidence)


def test_llm_score_accepts_bare_number() -> None:
    chat = FakeChatLLM('{"s": 0.25}')
    decision = LLMDecision(chat).evaluate("", [Question(key="s", kind="score")])
    assert decision.results["s"] == {"value": 0.25}


def test_choice_confidence_is_normalized_entropy() -> None:
    uniform = LLMDecision(FakeChatLLM(json.dumps({"q": {"a": 0.5, "b": 0.5}}))).evaluate(
        "", [Question(key="q", kind="choice", options=("a", "b"))]
    )
    assert uniform.confidence["q"] == pytest.approx(0.0)
    certain = LLMDecision(FakeChatLLM(json.dumps({"q": {"a": 1.0, "b": 0.0}}))).evaluate(
        "", [Question(key="q", kind="choice", options=("a", "b"))]
    )
    assert certain.confidence["q"] == pytest.approx(1.0)


# --------------------------------------------------------------------------- #
# LLM 后端：坏输出
# --------------------------------------------------------------------------- #


def test_llm_bad_json_error_chain_has_no_raw_response() -> None:
    """非法 JSON：消息带请求 key，且异常链上读不到模型原文（含 JSONDecodeError.doc）。"""
    chat = FakeChatLLM(f"{RAW_MARKER} 这不是 JSON")
    with pytest.raises(DecisionError) as info:
        LLMDecision(chat).evaluate("state", [_noul()])
    error = info.value
    assert error.__cause__ is None
    assert error.__context__ is None
    assert "q" in str(error)
    for linked in _exception_chain(error):
        assert RAW_MARKER not in str(linked)
        assert RAW_MARKER not in repr(getattr(linked, "doc", ""))
        assert RAW_MARKER not in repr(vars(linked))


STRICT_PARSE_REPLIES = [
    pytest.param('[{"q": {"yes": 1, "no": 0}}]', id="top-level-array"),
    pytest.param('```json\n{"q": {"yes": 1, "no": 0}}\n```', id="markdown-fence"),
    pytest.param('说明：{"q": {"yes": 1, "no": 0}} 以上。', id="extra-text"),
    pytest.param('{"q": {"yes": 1, "no": 0}, "q": {"yes": 0, "no": 1}}', id="duplicate-question-key"),
    pytest.param('{"q": {"yes": 1, "yes": 0}}', id="duplicate-option-key"),
]


@pytest.mark.parametrize("reply", STRICT_PARSE_REPLIES)
def test_llm_rejects_non_strict_json(reply: str) -> None:
    """严格解析：只接受完整响应为单个顶层对象，且无重复键。"""
    chat = FakeChatLLM(reply)
    with pytest.raises(DecisionError) as info:
        LLMDecision(chat).evaluate("state", [_noul()])
    assert "q" in str(info.value)


BAD_LLM_PAYLOADS = [
    pytest.param({}, "q", id="missing-key"),
    pytest.param({"q": {"a": 0.6, "c": 0.4}}, "q", id="illegal-option"),
    pytest.param({"q": {RAW_MARKER: 0.6, "b": 0.4}}, "q", id="raw-option-name-redacted"),
    pytest.param({"q": {"a": 1.2, "b": -0.2}}, "q", id="negative-probability"),
    pytest.param({"q": {"a": 0.0, "b": 0.0}}, "q", id="all-zero"),
    pytest.param({"q": {"a": 0.5, "b": 0.6}}, "q", id="sum-out-of-tolerance"),
    pytest.param({"q": {"a": "high", "b": 0.5}}, "q", id="non-numeric"),
    pytest.param({"q": {"a": float("nan"), "b": 0.5}}, "q", id="nan"),
    pytest.param({"q": {"a": 0.5, "b": 0.5}, "extra": {}}, "extra", id="unknown-key"),
]


@pytest.mark.parametrize(("payload", "expected_key"), BAD_LLM_PAYLOADS)
def test_llm_invalid_payload_raises_with_key(payload: dict, expected_key: str) -> None:
    chat = FakeChatLLM(json.dumps(payload))
    with pytest.raises(DecisionError) as info:
        LLMDecision(chat).evaluate(
            "state", [Question(key="q", kind="choice", options=("a", "b"))]
        )
    message = str(info.value)
    assert expected_key in message
    assert RAW_MARKER not in message


@pytest.mark.parametrize(
    ("delta", "accepted"),
    [(0.9e-6, True), (1.1e-6, False)],
    ids=["just-inside-tolerance", "just-outside-tolerance"],
)
def test_probability_tolerance_bounds(delta: float, accepted: bool) -> None:
    low, high = 0.5, 0.5 + delta
    total = low + high  # 与实现相同的浮点加法，避免边界抖动
    chat = FakeChatLLM(json.dumps({"q": {"a": low, "b": high}}))
    if accepted:
        probabilities = LLMDecision(chat).evaluate(
            "", [Question(key="q", kind="choice", options=("a", "b"))]
        ).results["q"]
        assert probabilities["a"] == pytest.approx(low / total, rel=0.0, abs=1e-15)
        assert probabilities["b"] == pytest.approx(high / total, rel=0.0, abs=1e-15)
    else:
        with pytest.raises(DecisionError, match="容差"):
            LLMDecision(chat).evaluate("", [Question(key="q", kind="choice", options=("a", "b"))])


def test_llm_score_out_of_scale_rejected() -> None:
    chat = FakeChatLLM(json.dumps({"s": {"value": 1.5}}))
    with pytest.raises(DecisionError, match="越界"):
        LLMDecision(chat).evaluate("", [Question(key="s", kind="score")])


def test_llm_score_invalid_shape_rejected() -> None:
    chat = FakeChatLLM(json.dumps({"s": {"value": 0.5, "extra": 1}}))
    with pytest.raises(DecisionError, match="s"):
        LLMDecision(chat).evaluate("", [Question(key="s", kind="score")])


#: 400 位整数：float() 会抛 OverflowError，必须转成 DecisionError。
BIG_INT = 10**400


def test_huge_integer_probability_is_decision_error() -> None:
    chat = FakeChatLLM(json.dumps({"q": {"a": BIG_INT, "b": 0}}))
    with pytest.raises(DecisionError, match="q"):
        LLMDecision(chat).evaluate("", [Question(key="q", kind="choice", options=("a", "b"))])


def test_huge_integer_score_is_decision_error() -> None:
    chat = FakeChatLLM(json.dumps({"s": {"value": BIG_INT}}))
    with pytest.raises(DecisionError, match="s"):
        LLMDecision(chat).evaluate("", [Question(key="s", kind="score")])


def test_huge_integer_scale_is_decision_error() -> None:
    with pytest.raises(DecisionError, match="s"):
        Question(key="s", kind="score", scale=(0.0, BIG_INT))


def test_overlong_integer_literal_is_decision_error() -> None:
    """超过解释器整数转换上限的数字字面量：json.loads 阶段就失败且不回显原文。"""
    reply = '{"q": {"a": ' + "9" * 5000 + ', "b": 0}}'
    chat = FakeChatLLM(reply)
    with pytest.raises(DecisionError) as info:
        LLMDecision(chat).evaluate("", [Question(key="q", kind="choice", options=("a", "b"))])
    assert "9" * 100 not in str(info.value)


# --------------------------------------------------------------------------- #
# 空输入与问题声明校验
# --------------------------------------------------------------------------- #


def test_empty_questions_give_empty_decision() -> None:
    chat = FakeChatLLM("never used")
    llm_decision = LLMDecision(chat).evaluate("state", [])
    assert llm_decision.results == {}
    assert llm_decision.confidence == {}
    assert chat.calls == []
    assert evaluate("state", []).results == {}


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(
            lambda: Question(key="q", kind="choice", options=("only",)), id="choice-single-option"
        ),
        pytest.param(
            lambda: Question(key="q", kind="choice", options=("a", "a")), id="choice-duplicate-option"
        ),
        pytest.param(lambda: Question(key="q", kind="noul", options=("yes",)), id="noul-with-options"),
        pytest.param(lambda: Question(key="q", kind="score", scale=(1.0, 1.0)), id="scale-not-increasing"),
        pytest.param(
            lambda: Question(key="q", kind="score", scale=(0.0, float("nan"))), id="scale-nan"
        ),
        pytest.param(lambda: Question(key="", kind="noul"), id="empty-key"),
        pytest.param(lambda: Question(key="q", kind="bogus"), id="unknown-kind"),  # type: ignore[arg-type]
        pytest.param(lambda: Question(key="q", kind="choice", options=()), id="choice-no-options"),
    ],
)
def test_question_construction_validation(factory: Callable[[], Question]) -> None:
    with pytest.raises(DecisionError):
        factory()


def test_duplicate_question_keys_rejected() -> None:
    question = _noul()
    with pytest.raises(DecisionError, match="重复"):
        evaluate("", [question, question])


def test_non_question_element_rejected() -> None:
    with pytest.raises(DecisionError):
        evaluate("", ["not-a-question"])  # type: ignore[list-item]


# --------------------------------------------------------------------------- #
# best / 不可变性
# --------------------------------------------------------------------------- #


def test_best_takes_first_declared_on_tie() -> None:
    decision = evaluate("", [Question(key="q", kind="choice", options=("first", "second"))])
    assert decision.results["q"] == {"first": 0.5, "second": 0.5}
    assert decision.best("q") == ("first", 0.5)


def test_best_picks_max_and_score_value() -> None:
    question = Question(
        key="q", kind="choice", options=("code", "write"), criteria={"code": "code bug"}
    )
    assert evaluate("code bug fix", [question]).best("q")[0] == "code"
    decision = evaluate("alpha", [Question(key="s", kind="score", scale=(0.0, 10.0), instructions="alpha")])
    assert decision.best("s") == ("value", 10.0)
    with pytest.raises(DecisionError):
        decision.best("missing")


def test_question_and_decision_are_frozen() -> None:
    question = _noul()
    decision = evaluate("", [question])
    with pytest.raises(FrozenInstanceError):
        question.key = "other"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        decision.confidence = {}  # type: ignore[misc]
