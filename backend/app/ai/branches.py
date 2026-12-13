"""四条分支子图：每条分支一套提示词、一份工具白名单。

为什么要拆成子图，而不是「一张图、按意图换工具集合」：

- 「预约只能生成卡片」这条产品约束，以前靠提示词第 6 条来劝模型别乱来；
  现在 ``propose_booking`` 只出现在 booking 分支，模型在别的分支
  **结构上就拿不到**这个工具——约束从「请求模型配合」变成「图里没有」。
- 每条分支的提示词只写自己那段事的规则，比一份万能提示词更容易改：
  改查询话术不会碰到预约流程，反之亦然。
- 每条分支都能单独编译、单独测工具白名单，回归时不必跑整条链路。

子图编译时**不挂 checkpointer**：会话存档由父图统一管，子图再挂一份会
把同一轮消息写两遍。子图只返回 ``{"messages": [...]}``，父图的
``add_messages`` 归并器会把它们并进同一份状态。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from langchain_core.messages import SystemMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from app.ai.agent_tools import (
    find_free_slots,
    get_lab,
    list_devices,
    list_labs,
    list_my_bookings,
    propose_booking,
    search_knowledge,
    validate_booking_draft,
)
from app.ai.context import runtime_context
from app.ai.prompts import BRANCH_PROMPTS, render_prompt
from app.ai.state import (
    INTENT_BOOKING,
    INTENT_GENERAL,
    INTENT_KNOWLEDGE,
    INTENT_QUERY,
    AgentState,
)


@dataclass(frozen=True)
class BranchSpec:
    """一条分支的「配置」：意图、提示词、可用工具。

    frozen 是为了让这些配置在进程里只有一份、谁也不能中途改——
    否则某个请求把 query 分支的工具改了，其它并发请求跟着遭殃。
    """

    intent: str
    prompt: str
    tools: tuple[BaseTool, ...]


# 查询类分支也需要 search_knowledge：用户问「能约几个小时」时，光靠预约表
# 答不了。真正的边界是「能不能生成卡片」，不是「能不能查手册」。
_QUERY_TOOLS: tuple[BaseTool, ...] = (
    list_labs,
    get_lab,
    list_devices,
    find_free_slots,
    list_my_bookings,
    search_knowledge,
)

BRANCH_SPECS: dict[str, BranchSpec] = {
    INTENT_BOOKING: BranchSpec(
        intent=INTENT_BOOKING,
        prompt=BRANCH_PROMPTS[INTENT_BOOKING],
        tools=(
            list_labs,
            get_lab,
            list_devices,
            find_free_slots,
            list_my_bookings,
            validate_booking_draft,
            propose_booking,
            search_knowledge,
        ),
    ),
    INTENT_QUERY: BranchSpec(
        intent=INTENT_QUERY,
        prompt=BRANCH_PROMPTS[INTENT_QUERY],
        tools=_QUERY_TOOLS,
    ),
    INTENT_KNOWLEDGE: BranchSpec(
        intent=INTENT_KNOWLEDGE,
        prompt=BRANCH_PROMPTS[INTENT_KNOWLEDGE],
        tools=(search_knowledge,),
    ),
    # 兜底分支不绑工具：越界问题和澄清追问都不该动数据库。
    INTENT_GENERAL: BranchSpec(
        intent=INTENT_GENERAL,
        prompt=BRANCH_PROMPTS[INTENT_GENERAL],
        tools=(),
    ),
}


def build_branch(spec: BranchSpec, model: Any):
    """把一条分支编译成子图：``START → agent → (tools → agent)* → END``。

    Args:
        spec: 分支配置（提示词 + 工具白名单）。
        model: 已配置好的对话模型（未绑工具），这里按分支自己绑定。

    Returns:
        CompiledStateGraph: 可以直接 ``graph.add_node(spec.intent, ...)``
        挂到父图上；也可以单独 ``ainvoke`` 做单元测试。
    """
    # bind_tools 只把这条分支允许的工具告诉模型。general 分支没有工具，
    # 直接不绑——模型连「工具」这个选项都看不到，自然不会编造调用。
    bound = model.bind_tools(list(spec.tools)) if spec.tools else model

    async def call_model(state: AgentState, config: RunnableConfig):
        """分支里的 ``agent`` 节点：拼「分支提示词 + 运行时上下文 + 历史」。"""
        # 提示词每轮现拼：当前时间会变，写进 checkpointer 会越堆越多。
        messages = [
            SystemMessage(render_prompt(spec.prompt, runtime_context(config))),
            *state["messages"],
        ]
        response = await bound.ainvoke(messages)
        return {"messages": [response]}

    graph = StateGraph(AgentState)
    graph.add_node("agent", call_model)
    graph.add_edge(START, "agent")

    if spec.tools:
        # ToolNode 读上一条 AI 消息里的 tool_calls，逐个执行并包成 ToolMessage；
        # 工具抛异常时它生成 status="error" 的消息，模型据此改口。
        graph.add_node("tools", ToolNode(list(spec.tools)))
        # 有工具就允许「再想一轮」：没调工具直接结束，调了就进 tools 再回来。
        graph.add_conditional_edges("agent", tools_condition)
        graph.add_edge("tools", "agent")
    else:
        graph.add_edge("agent", END)

    # 注意这里没有 checkpointer：存档由父图统一负责。
    return graph.compile()
