"""知识库检索冒烟：固定问题 + 三路召回对比 + 融合 top3 + 延迟与稳定性。

用法（在 ``backend`` 下）：

    .\\.venv\\Scripts\\python.exe -m scripts.kb_smoke

脚本只读取集合、不写库；每个问题查一次用于输出与延迟统计，再连查一次
比对 top1 的 ``doc_id`` 是否一致（同样输入应为确定性结果）。

输出里的 ``routes`` 是「这块被哪几路召回」：
``dense`` = 语义向量，``bm25_body`` = 正文关键词，``bm25_title`` = 标题/章节关键词。
"""

from __future__ import annotations

import asyncio
import statistics
import time

from app.knowledge.embedding import DashScopeEmbedder
from app.knowledge.store import ROUTE_BM25_BODY, ROUTE_BM25_TITLE, ROUTE_DENSE
from app.services.knowledge_service import KnowledgeService

QUESTIONS = [
    "人工智能实验室能容纳多少人",
    "预约需要提前多久提交",
    "取消预约有什么限制",
    "六轴机械臂使用要注意什么",
    "3D 打印机怎么通风",
]

ROUTE_LABELS = {
    ROUTE_DENSE: "语义",
    ROUTE_BM25_BODY: "正文BM25",
    ROUTE_BM25_TITLE: "标题BM25",
}


def _field(hit, name: str):
    """兼容两种命中：store 直接返回的 dict 与服务层返回的 KnowledgeHitOut。"""
    return hit.get(name) if isinstance(hit, dict) else getattr(hit, name)


def _top1(hits) -> tuple[str, str] | None:
    """取 top1 的 (doc_id, section)；无结果时返回 None。"""
    if not hits:
        return None
    return str(_field(hits[0], "doc_id")), str(_field(hits[0], "section"))


def _route_top1(route_hits: dict[str, list[dict]], route: str) -> str:
    """某一路 top1 的 chunk_id（没有命中就返回「无」）。"""
    hits = route_hits.get(route) or []
    return hits[0]["chunk_id"] if hits else "无"


async def main() -> None:
    service = KnowledgeService(embedder=DashScopeEmbedder())
    store = service.store
    print(f"集合：{store.collection_name}  块数：{await store.count()}")
    print(f"参数：recall_k={store.recall_k}  rrf_k={store.rrf_k}  min_similarity={store.min_similarity}")

    latencies: list[float] = []
    first_top1: dict[str, tuple[str, str] | None] = {}
    max_similarity = 0.0
    route_wins = {route: 0 for route in ROUTE_LABELS}

    for question in QUESTIONS:
        started = time.perf_counter()
        # 只 embed 一次：向量给语义路，原文给 BM25 两路
        vector = (await service.embedder.embed([question]))[0]
        hits = await service.store.search(vector, question, top_k=3)
        elapsed = (time.perf_counter() - started) * 1000
        latencies.append(elapsed)
        first_top1[question] = _top1(hits)
        if hits:
            max_similarity = max(max_similarity, float(_field(hits[0], "similarity")))
            for route in _field(hits[0], "routes"):
                route_wins[route] = route_wins.get(route, 0) + 1

        # 三路各自的 top1：用来确认「关键词路确实捞回了语义路漏掉的块」
        route_hits = await store._call(store._search_routes_sync, vector, question)

        print(f"\nQ: {question}  ({elapsed:.0f}ms)")
        print(
            "  各路 top1 → "
            + "  ".join(f"{ROUTE_LABELS[route]}={_route_top1(route_hits, route)}" for route in ROUTE_LABELS)
        )
        for hit in hits:
            routes = "+".join(ROUTE_LABELS.get(name, name) for name in _field(hit, "routes"))
            print(
                f"  {float(_field(hit, 'similarity')):.3f} (rrf {float(_field(hit, 'score')):.5f}) [{routes}]  "
                f"{_field(hit, 'doc_id')} / {_field(hit, 'section')}"
            )
            print(f"        {str(_field(hit, 'content'))[:60]}")

    stable = 0
    print("\n稳定性复检（同一问题连查两次，比较 top1 doc_id）")
    for question in QUESTIONS:
        hits = await service.search(question, top_k=3)
        current = _top1(hits)
        first = first_top1[question]
        same = current is not None and first is not None and current[0] == first[0]
        stable += same
        current_doc = current[0] if current else "无结果"
        first_doc = first[0] if first else "无结果"
        print(f"  {'OK  ' if same else 'DIFF'} {question}：首查 {first_doc} → 复查 {current_doc}")

    print(
        f"\n延迟 p50={statistics.median(latencies):.0f}ms  "
        f"max={max(latencies):.0f}ms  min={min(latencies):.0f}ms"
    )
    print(f"最高 similarity={max_similarity:.4f}  top1 稳定 {stable}/{len(QUESTIONS)}")
    print("融合 top1 的召回来源统计：" + "  ".join(f"{k}={v}" for k, v in route_wins.items()))


if __name__ == "__main__":
    asyncio.run(main())
