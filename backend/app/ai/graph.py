"""LangGraph 对话图：先判意图，再进对应分支。

改造前是一张「模型 ↔ 工具」的循环图，八个工具全绑在一个模型上；
现在换成路由式工作流：

    START → router ─┬→ booking    → END   （办理预约、生成卡片）
                    ├→ query      → END   （查实验室 / 设备 / 空档 / 我的预约）
                    ├→ knowledge  → END   （手册、制度、安全规范）
                    └→ general    → END   （闲聊、越界、意图不明时追问）

三个角色分工清楚：

- ``router`` 节点只做分类，调一次结构化输出，把结果写进 ``state["route"]``；
- 条件边按意图选分支，跳转逻辑只有一个函数（``_pick_branch``），
  想加一条分支 = 在 ``branches.BRANCH_SPECS`` 里加一项；
- 四条分支是独立子图（见 ``branches.py``），各自有提示词与工具白名单，
  消息通过 ``add_messages`` 并回父状态，所以「分支说过的话」不会丢。

为什么不把 router 也做成「让模型自己决定调哪个工具」：那样路由失败时
没有任何可检查的产物。现在每轮都有一条 ``route`` 记录（意图、置信度、
理由），既能推给前端，也能在日志里复盘「这轮为什么走错」。
"""

from __future__ import annotations

from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from app.ai.branches import BRANCH_SPECS, build_branch
from app.ai.llm import get_chat_model
from app.ai.router import RouteDecision, decide
from app.ai.state import INTENT_GENERAL, AgentState


def _pick_branch(state: AgentState) -> str:
    """条件边：读 router 写下的意图，返回接下来要跑的分支节点名。

    兜底很重要：状态里没有 route（理论上不会发生）或者意图不在
    ``BRANCH_SPECS`` 里时，宁可走 general，也不要让图走不通。
    """
    route = state.get("route") or {}
    intent = route.get("intent")
    return intent if intent in BRANCH_SPECS else INTENT_GENERAL


def build_agent_graph(checkpointer: BaseCheckpointSaver, model: Any | None = None):
    """编译对话图。

    Args:
        checkpointer: 会话状态存储；生产环境是 Redis，测试可传内存实现。
            它负责每轮结束后把消息列表存下来，下一轮再自动读回来。
        model: 可选的对话模型（测试注入用）；不传就用进程单例
            ``get_chat_model()``。

    Returns:
        CompiledStateGraph: 可直接 ``ainvoke``（拿全部结果）或
        ``astream``（边跑边吐）的图。
    """
    chat_model = model or get_chat_model()
    # 路由判定复用一个「结构化输出」包装器：每轮重新包装会多一次对象构造，
    # 也让日志里的 run 名字乱掉。
    router_runnable = chat_model.with_structured_output(RouteDecision)

    async def route_node(state: AgentState, config: RunnableConfig):
        """router 节点：判定意图并写进状态（同时会被流式事件读走）。"""
        route = await decide(router_runnable, list(state["messages"]))
        return {"route": route}

    graph = StateGraph(AgentState)
    graph.add_node("router", route_node)

    for spec in BRANCH_SPECS.values():
        # 子图当节点用：把编译好的 StateGraph 直接挂上来，
        # 子图内部是自己的一小段「agent ↔ tools」循环。
        graph.add_node(spec.intent, build_branch(spec, chat_model))
        # 分支跑完就结束整轮：分支之间不串联，避免「路由对了却越走越远」。
        graph.add_edge(spec.intent, END)

    graph.add_edge(START, "router")
    vertex_map = {spec.intent: spec.intent for spec in BRANCH_SPECS.values()}
    graph.add_conditional_edges("router", _pick_branch, vertex_map)

    return graph.compile(checkpointer=checkpointer)
