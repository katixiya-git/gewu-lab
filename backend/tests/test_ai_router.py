"""意图路由：结构化判定与三条兜底路径。

对应 ``backend/app/ai/router.py::decide``。路由是「尽力而为」的一步，
所以这里重点测的不是「判得准不准」（那要靠真模型跑），而是：

- 判出来之后字段齐不齐（意图、中文名、置信度）；
- 模型超时/报错/返回怪东西时，是否稳稳退回 general 而不是把整轮搞崩；
- 把握不够时是否退回去追问，而不是猜一个分支。
"""

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from app.ai.router import RouteDecision, decide
from app.ai.state import (
    INTENT_BOOKING,
    INTENT_GENERAL,
    INTENT_KNOWLEDGE,
    INTENT_QUERY,
    MIN_ROUTE_CONFIDENCE,
)


class FakeRouter:
    """假的结构化输出包装器：记录收到的 prompt，回放给定结果或异常。"""

    def __init__(self, result=None, exc: BaseException | None = None):
        self._result = result
        self._exc = exc
        self.prompt = None

    async def ainvoke(self, prompt):
        self.prompt = prompt
        if self._exc is not None:
            raise self._exc
        return self._result


def _messages(*texts: str) -> list:
    """把若干句话拼成「历史 + 本轮」：最后一条是本轮用户输入。"""
    result: list = []
    for index, text in enumerate(texts):
        role = HumanMessage if index % 2 == 0 else AIMessage
        result.append(role(text))
    return result


@pytest.mark.parametrize(
    ("intent", "label"),
    [
        (INTENT_BOOKING, "办理预约"),
        (INTENT_QUERY, "查询数据"),
        (INTENT_KNOWLEDGE, "规则问答"),
        (INTENT_GENERAL, "通用对话"),
    ],
)
async def test_decision_is_mapped_to_route_state(intent, label):
    router = FakeRouter(RouteDecision(intent=intent, confidence=0.92, reason="测试"))

    route = await decide(router, _messages("你好"))

    assert route["intent"] == intent
    assert route["label"] == label
    assert route["confidence"] == 0.92
    assert route["reason"] == "测试"


async def test_history_and_current_message_are_sent_to_router():
    router = FakeRouter(RouteDecision(intent=INTENT_BOOKING, confidence=0.9))

    await decide(router, [HumanMessage("明天下午有实验室吗"), AIMessage("有的"), HumanMessage("就订这个")])

    texts = [message.content for message in router.prompt]
    # 历史在前、本轮在后，而且是本轮这句话（不是历史里那句）
    assert texts[1:] == ["明天下午有实验室吗", "有的", "就订这个"]
    assert texts[0].startswith("你是「格物」")  # 路由提示词


async def test_history_is_trimmed_to_the_last_six_messages():
    router = FakeRouter(RouteDecision(intent=INTENT_QUERY, confidence=0.8))

    await decide(router, _messages(*[f"第{i}句" for i in range(10)]))

    # 1 条系统提示 + 最多 6 条历史 + 本轮
    assert len(router.prompt) <= 8


async def test_low_confidence_falls_back_to_general():
    router = FakeRouter(RouteDecision(intent=INTENT_QUERY, confidence=MIN_ROUTE_CONFIDENCE - 0.1))

    route = await decide(router, _messages("帮我约一下"))

    assert route["intent"] == INTENT_GENERAL
    # 置信度原样带出去：前端能看出「这次是低把握兜底」
    assert route["confidence"] == pytest.approx(MIN_ROUTE_CONFIDENCE - 0.1, abs=0.01)
    assert "置信度不足" in route["reason"]


async def test_router_exception_falls_back_to_general():
    router = FakeRouter(exc=TimeoutError("router timeout"))

    route = await decide(router, _messages("你好"))

    assert route["intent"] == INTENT_GENERAL
    assert route["confidence"] == 0.0
    assert "路由调用失败" in route["reason"]


async def test_unparsable_decision_falls_back_to_general():
    router = FakeRouter({"unexpected": "shape"})

    route = await decide(router, _messages("你好"))

    assert route["intent"] == INTENT_GENERAL
    assert "无法解析" in route["reason"]


async def test_dict_decision_is_accepted():
    """模型偶尔直接回 dict（不走 pydantic），这也该被认下来。"""
    router = FakeRouter({"intent": INTENT_KNOWLEDGE, "confidence": 0.7, "reason": "手册问题"})

    route = await decide(router, _messages("安全准入怎么考"))

    assert route["intent"] == INTENT_KNOWLEDGE


async def test_empty_messages_falls_back_without_calling_the_model():
    router = FakeRouter(RouteDecision(intent=INTENT_BOOKING, confidence=0.9))

    route = await decide(router, [])

    assert route["intent"] == INTENT_GENERAL
    assert router.prompt is None
