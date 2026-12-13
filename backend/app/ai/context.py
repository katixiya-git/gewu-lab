"""运行时上下文：把「现在几点、当前是谁」拼成一段可注入提示词的文本。

为什么单独一个模块：路线判定（router）、四条分支都必须在提示词里看到同一份
「当前时间」。以前这段逻辑长在 ``graph.py`` 里，只有一张图，放哪都行；
现在有四张分支子图 + 一个路由节点，谁都不该反向依赖图装配代码，
于是抽成一个没有依赖的小模块。

为什么每轮现拼而不是写进提示词：日期、星期是「会变」的，
写死进去，第二天用户问「明天」就算错。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from langchain_core.runnables import RunnableConfig

# 中国没有夏令时，直接用固定 UTC+8，省掉 Windows 上缺失的 tzdata 依赖。
SHANGHAI = timezone(timedelta(hours=8), name="CST")

_WEEKDAYS = "一二三四五六日"


def runtime_context(config: RunnableConfig) -> str:
    """拼运行时上下文：当前时间与用户姓名。

    Args:
        config: LangGraph 逐节点传下来的「背包」，里面放着这次请求的
            会话 id、用户 id、用户姓名等信息。

    Returns:
        多行文本，形如 ``当前时间：2026-12-13 23:05（周日）``。
    """
    now = datetime.now(SHANGHAI)
    lines = [f"当前时间：{now:%Y-%m-%d %H:%M}（周{_WEEKDAYS[now.weekday()]}）"]
    user_name = (config.get("configurable") or {}).get("user_name")
    if user_name:
        lines.append(f"当前用户：{user_name}")
    return "\n".join(lines)


def message_text(message: object) -> str:
    """从 LangChain 消息里取纯文本（兼容字符串与内容块列表两种形态）。

    老模型只返回一个字符串；支持多模态或工具调用的模型会返回
    ``[{"type": "text", "text": "..."}, ...]`` 这样的块列表。
    路由判定只需要文字，图片/音频一律忽略。
    """
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(block.get("text", ""))
    return "".join(parts)
