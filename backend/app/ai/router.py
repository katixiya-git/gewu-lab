"""意图路由：一次结构化的模型调用，决定这轮进哪条分支。

以前「判意图」是靠一份大提示词让模型自己决定调哪个工具——模型确实能判，
但失败了没人拦：它可能在闲聊里调 ``propose_booking``，也可能把「预约要
提前多久」当成本地问题瞎答。

现在把判定拎成一个独立节点，好处有三：

1. 判定有「输出契约」（``RouteDecision``），字段缺失、置信度低都能被代码
   拦住，而不是混在自然语言里猜；
2. 判定结果会写进状态、推给前端，用户能看到「已识别：办理预约」，
   出问题时也查得到这轮走错了哪一步；
3. 分支的工具白名单是结构性的，模型在 query 分支根本拿不到
   ``propose_booking``，不靠提示词劝。

代价是每轮多一次模型调用（输出只有三个字段，约 0.5–1 秒）。
换来的是「路由错了会退回追问」这种可预期行为，值。
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from app.ai.context import message_text
from app.ai.prompts import ROUTER_PROMPT
from app.ai.state import (
    INTENT_GENERAL,
    INTENT_LABELS,
    INTENTS,
    MIN_ROUTE_CONFIDENCE,
    RouteState,
)

logger = logging.getLogger(__name__)

# 判定时带几轮历史：像「就订这个」「那后天呢」这种指代，只看本轮是判不出来的。
# 6 条大约是三问三答，够用又不会让路由调用的输入无限膨胀。
_HISTORY_MESSAGES = 6


class RouteDecision(BaseModel):
    """路由模型的结构化输出。

    用 pydantic 模型而不是「让模型返回 JSON 字符串再自己 parse」：
    ``with_structured_output`` 会把字段定义转成 tool schema 交给模型，
    模型拿不到合法结构时 SDK 会直接报错，我们就能走兜底，而不是
    在对话里塞一段坏 JSON。
    """

    intent: Literal["booking", "query", "knowledge", "general"] = Field(
        description="这一轮属于哪条分支",
    )
    confidence: float = Field(
        default=0.7,
        ge=0.0,
        le=1.0,
        description="判定的把握，0 到 1",
    )
    reason: str = Field(
        default="",
        max_length=120,
        description="一句话说明为什么这么判，便于排查，不展示给用户",
    )


def fallback_route(reason: str) -> RouteState:
    """兜底路由：模型没判出来、或判得太没把握时，退回 general 追问。"""
    return RouteState(
        intent=INTENT_GENERAL,
        label=INTENT_LABELS[INTENT_GENERAL],
        confidence=0.0,
        reason=reason,
    )


def _as_decision(raw: Any) -> RouteDecision | None:
    """把模型返回值收敛成 ``RouteDecision``（兼容 dict 与非法结构）。"""
    if isinstance(raw, RouteDecision):
        return raw
    if isinstance(raw, dict):
        try:
            return RouteDecision.model_validate(raw)
        except ValueError:
            return None
    return None


async def decide(runnable, messages: list[BaseMessage]) -> RouteState:
    """判定本轮意图。

    Args:
        runnable: ``model.with_structured_output(RouteDecision)`` 的结果，
            在图装配时建好复用，避免每轮重新包装。
        messages: 图状态里的消息列表，最后一条是本轮用户输入，
            前面是 checkpoint 里读回来的历史。

    Returns:
        RouteState: 永远返回一个合法结果。判不出来就是 general，
        绝不让「路由失败」把整轮对话搞崩——对话本身比分类重要。
    """
    if not messages:
        return fallback_route("没有可判定的输入")

    history = list(messages[:-1])[-_HISTORY_MESSAGES:]
    current = HumanMessage(message_text(messages[-1]))
    prompt = [SystemMessage(ROUTER_PROMPT), *history, current]

    try:
        raw = await runnable.ainvoke(prompt)
    except Exception as exc:  # noqa: BLE001 - 路由是「尽力而为」的一步，任何异常都兜底
        logger.warning("意图路由调用失败，回退到 general：%s", exc)
        return fallback_route("路由调用失败")

    decision = _as_decision(raw)
    if decision is None:
        logger.warning("意图路由返回了无法解析的结果：%r", raw)
        return fallback_route("路由结果无法解析")

    intent = decision.intent if decision.intent in INTENTS else INTENT_GENERAL
    confidence = max(0.0, min(1.0, float(decision.confidence)))
    if confidence < MIN_ROUTE_CONFIDENCE:
        # 把握不够就去追问，而不是猜一个分支——猜错分支的体验比多问一句差得多。
        logger.info(
            "意图置信度 %.2f 低于 %.2f，回退 general（原判定 %s：%s）",
            confidence,
            MIN_ROUTE_CONFIDENCE,
            intent,
            decision.reason,
        )
        return RouteState(
            intent=INTENT_GENERAL,
            label=INTENT_LABELS[INTENT_GENERAL],
            confidence=round(confidence, 2),
            reason=f"置信度不足，原判定 {intent}",
        )

    logger.info("意图路由：%s（%.2f）%s", intent, confidence, decision.reason)
    return RouteState(
        intent=intent,
        label=INTENT_LABELS[intent],
        confidence=round(confidence, 2),
        reason=decision.reason,
    )
