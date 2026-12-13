"""路由工作流的装配：分支白名单、条件边与端到端走通。

这一层测的是「骨架对不对」：路由判完之后，是不是真的进了对应分支、
进分支时绑的工具是不是白名单里的那几个、分支内部还能不能正常跑完一轮。
模型本身是假的（FakeModel），真模型的效果靠手工冒烟和提示词测试兜。
"""

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import MemorySaver

from app.ai.branches import BRANCH_SPECS, build_branch
from app.ai.graph import _pick_branch, build_agent_graph
from app.ai.router import RouteDecision
from app.ai.state import (
    INTENT_BOOKING,
    INTENT_GENERAL,
    INTENT_KNOWLEDGE,
    INTENT_QUERY,
    INTENTS,
)

CONFIG = {
    "configurable": {"user_id": 1, "user_name": "张三", "thread_id": "test-thread"},
    "recursion_limit": 12,
}


class FakeBound:
    """bind_tools 之后的模型：记录这次分支绑了哪些工具。"""

    def __init__(self, model: "FakeModel", tools: list):
        self.model = model
        self.tools = [tool.name for tool in tools]

    async def ainvoke(self, messages, config=None):
        self.model.calls.append({"system": messages[0].content, "tools": list(self.tools)})
        return AIMessage(self.model.answer)


class FakeModel:
    """够 build_agent_graph 用的假模型：结构化输出给判定，普通调用给答案。"""

    def __init__(self, decision: RouteDecision, answer: str = "好的，已为你处理。"):
        self.decision = decision
        self.answer = answer
        self.calls: list[dict] = []
        self.router_prompt = None

    def with_structured_output(self, schema):
        model = self

        class _Structured:
            async def ainvoke(self, prompt):
                model.router_prompt = prompt
                return model.decision

        return _Structured()

    def bind_tools(self, tools):
        return FakeBound(self, list(tools))

    async def ainvoke(self, messages, config=None):
        self.calls.append({"system": messages[0].content, "tools": []})
        return AIMessage(self.answer)


def _graph(decision: RouteDecision, answer: str = "好的，已为你处理。") -> tuple:
    model = FakeModel(decision, answer)
    return build_agent_graph(MemorySaver(), model=model), model


async def _run(graph, text: str = "帮我约明天下午两点到四点的人工智能实验室"):
    return await graph.ainvoke({"messages": [HumanMessage(text)]}, CONFIG)


@pytest.mark.parametrize("intent", INTENTS)
async def test_each_intent_reaches_its_own_branch(intent):
    graph, model = _graph(RouteDecision(intent=intent, confidence=0.9))

    state = await _run(graph)

    assert state["route"]["intent"] == intent
    # 分支走完会把自己的系统提示词交给模型——用它来判断进的是哪条分支
    assert model.calls[-1]["system"].startswith(BRANCH_SPECS[intent].prompt[:20])


async def test_booking_branch_binds_all_tools_including_propose():
    graph, model = _graph(RouteDecision(intent=INTENT_BOOKING, confidence=0.9))

    await _run(graph)

    bound = model.calls[-1]["tools"]
    assert "propose_booking" in bound
    assert "validate_booking_draft" in bound
    assert len(bound) == len(BRANCH_SPECS[INTENT_BOOKING].tools)


@pytest.mark.parametrize("intent", [INTENT_QUERY, INTENT_KNOWLEDGE])
async def test_non_booking_branches_never_get_propose_booking(intent):
    graph, model = _graph(RouteDecision(intent=intent, confidence=0.9))

    await _run(graph, "实验室的开放时间是什么")

    bound = model.calls[-1]["tools"]
    assert "propose_booking" not in bound
    assert "validate_booking_draft" not in bound


async def test_knowledge_branch_only_gets_search_knowledge():
    graph, model = _graph(RouteDecision(intent=INTENT_KNOWLEDGE, confidence=0.9))

    await _run(graph, "预约要提前多久")

    assert model.calls[-1]["tools"] == ["search_knowledge"]


async def test_general_branch_binds_no_tools_at_all():
    graph, model = _graph(RouteDecision(intent=INTENT_GENERAL, confidence=0.9))

    await _run(graph, "你能做什么")

    assert model.calls[-1]["tools"] == []
    assert "接待同事" in model.calls[-1]["system"]


async def test_low_confidence_goes_through_general_branch():
    graph, model = _graph(RouteDecision(intent=INTENT_BOOKING, confidence=0.2))

    state = await _run(graph)

    assert state["route"]["intent"] == INTENT_GENERAL
    assert model.calls[-1]["tools"] == []


async def test_graph_exposes_router_and_four_branches():
    graph, _ = _graph(RouteDecision(intent=INTENT_GENERAL, confidence=0.9))
    nodes = set(graph.get_graph().nodes)

    assert {"router", *INTENTS} <= nodes


@pytest.mark.parametrize(
    ("route", "expected"),
    [
        (None, INTENT_GENERAL),
        ({}, INTENT_GENERAL),
        ({"intent": "unknown"}, INTENT_GENERAL),
        ({"intent": INTENT_BOOKING}, INTENT_BOOKING),
        ({"intent": INTENT_QUERY}, INTENT_QUERY),
    ],
)
def test_pick_branch_falls_back_to_general(route, expected):
    assert _pick_branch({"route": route}) == expected


def test_tool_branches_get_a_tool_node_but_general_does_not():
    """带工具的分支必须有 tools 节点，通用对话分支不该有（它没有工具可调）。"""

    model = FakeModel(RouteDecision(intent=INTENT_GENERAL, confidence=0.9))
    with_tools = build_branch(BRANCH_SPECS[INTENT_QUERY], model)
    without = build_branch(BRANCH_SPECS[INTENT_GENERAL], model)

    assert "tools" in set(with_tools.get_graph().nodes)
    assert set(without.get_graph().nodes) == {"__start__", "agent", "__end__"}

