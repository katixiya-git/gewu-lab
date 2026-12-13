"""Agent 路由冒烟：把几类用户话术依次喂给「路由工作流」，打印判定与回答。

这不是评测，是「装完能跑」的最小验证：

- 路由节点是否真的被判成预期意图（``intent`` 与预期不符会标 ✗）；
- 分支是否真的调了工具（``tools``）／是否越权调了别的分支的工具；
- 整条链路（Redis checkpointer + 百炼模型 + 子图）是否通。

跑之前确认 ``.env`` 里的 ``AI_API_KEY`` 与 ``REDIS_URL`` 可用：

    python -m scripts.agent_smoke
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime

from app.db import close_db
from app.services.ai_service import AiService

# (预期意图, 用户的话)：每句单开一个会话，互不干扰
CASES: list[tuple[str, str]] = [
    ("booking", "帮我约明天下午两点到四点的人工智能实验室，5 个人，我叫张三，电话 13800001111"),
    ("query", "现在有哪些实验室可以借？"),
    ("knowledge", "预约要提前多久？"),
    ("knowledge", "临时取消会违约吗"),
    ("general", "你能做什么？"),
    ("booking", "就订这个吧"),
    ("general", "今天天气怎么样"),
]


def _clip(text: str, limit: int = 90) -> str:
    text = (text or "").replace("\n", " ").strip()
    return text if len(text) <= limit else f"{text[:limit]}…"


async def main() -> int:
    service = AiService()
    try:
        await service.ensure_ready()
    except Exception as exc:  # noqa: BLE001 —— 冒烟脚本要把原因原样打出来
        print(f"✗ Agent 不可用：{exc}")
        return 1
    print(f"model={service._settings.ai_model}\n")
    # 每次跑用新的会话号：checkpoint 里留着上一次的对话，会让「就订这个吧」
    # 这类依赖上下文的句子带上历史，看不出干净的效果。
    run_id = datetime.now().strftime("%m%d%H%M%S")
    mismatched = 0
    for index, (expect, message) in enumerate(CASES, start=1):
        result = await service.chat(
            message,
            user_id=1,
            user_name="张三",
            session_id=f"agent-smoke-{run_id}-{index}",
        )
        route = result.route
        intent = route.intent if route else "?"
        label = route.label if route else "?"
        confidence = route.confidence if route else 0.0
        tools = [name for name in result.tools]
        mark = "✓" if intent == expect else "✗"
        if intent != expect:
            mismatched += 1
        print(f"{mark} [{intent:9}] 置信度 {confidence:.2f}  {label}")
        print(f"   问：{message}")
        print(f"   答：{_clip(result.reply)}")
        print(f"   工具：{tools or '（无）'}")
        card = result.booking_card
        if card:
            print(f"   卡片：{card.lab_name} {card.booking_date} {card.start_time}-{card.end_time} {card.people_count} 人")
        print()

    total = len(CASES)
    print(f"路由命中 {total - mismatched}/{total}，未命中 {mismatched}")
    # 工具调用开了 MySQL 连接池，脚本退出前主动释放，免得 asyncio 收尾时报
    # 「Event loop is closed」
    await close_db()
    return 0 if mismatched == 0 else 2


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
