"""对话图的共享状态与意图常量。

改造后的图不再是「一个 agent ↔ tools 循环」，而是「先判意图、再进分支」：

    START → router ─┬→ booking    （办理预约：校验、生成卡片、预约规则）
                    ├→ query      （查数据：实验室、设备、空档、我的预约）
                    ├→ knowledge  （规则问答：手册、制度、安全规范）
                    └→ general    （兜底：闲聊、越界、意图不明时追问）

所以状态里比原来多了一个 ``route`` 字段：``router`` 节点把判定结果写进去，
分支节点与流式事件都从它读。``messages`` 仍然由 LangGraph 的
``add_messages`` 归并——分支子图写回的消息会自动并进父状态，
不会出现「分支说的话丢了」。

为什么意图用字符串常量而不是 Enum：它们要直接被路由模型的
``Literal`` 校验、写进 JSON 事件、还要当节点名用，字符串最省事。
"""

from __future__ import annotations

from typing import NotRequired, TypedDict

from langgraph.graph import MessagesState

# 四个意图。顺序无所谓，但「兜底」永远放最后，读代码时一眼能看到兜底在哪。
INTENT_BOOKING = "booking"
INTENT_QUERY = "query"
INTENT_KNOWLEDGE = "knowledge"
INTENT_GENERAL = "general"

INTENTS: tuple[str, ...] = (INTENT_BOOKING, INTENT_QUERY, INTENT_KNOWLEDGE, INTENT_GENERAL)

# 给前端看的中文名：路由事件里带一份，前端不用自己维护映射表。
INTENT_LABELS: dict[str, str] = {
    INTENT_BOOKING: "办理预约",
    INTENT_QUERY: "查询数据",
    INTENT_KNOWLEDGE: "规则问答",
    INTENT_GENERAL: "通用对话",
}

# 置信度低于这个值就退回 general 追问澄清：
# 猜错分支的代价（答非所问、答了但没有卡片）比多问一句大得多。
MIN_ROUTE_CONFIDENCE = 0.55

# 路由节点名。流式输出里要按它过滤：路由那一步是结构化输出，
# 模型吐的是 JSON（`{"intent": "booking", ...}`），不能当正文推给用户。
ROUTER_NODE = "router"


class RouteState(TypedDict):
    """路由判定结果，由 ``router`` 节点写入状态。

    字段刻意保持「可以 JSON 序列化」：它会原样变成 SSE 事件的 data，
    也会被 checkpointer 存进 Redis（pydantic 对象存不住）。
    """

    intent: str
    label: str
    confidence: float
    reason: str


class AgentState(MessagesState):
    """图状态：在 ``MessagesState`` 基础上加一个路由结果。

    ``NotRequired`` 让「只有 router 节点写过之后才有 route」成立：
    首轮进入图时输入里没有这个键，用 ``total=False`` 会更乱，
    所以这里只对新增字段放宽。
    """

    route: NotRequired[RouteState | None]
