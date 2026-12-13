"""知识库召回效果评测：单路 vs 融合。

用法（在 ``backend`` 下）：

    .\\.venv\\Scripts\\python.exe -m scripts.kb_eval
    .\\.venv\\Scripts\\python.exe -m scripts.kb_eval --top-k 5 --json out.json

评测口径（每次查询只算一次 embedding，四条路线共用）：

- ``dense``        只用语义向量一路；
- ``bm25_body``    只用正文关键词一路；
- ``bm25_title``   只用标题/章节关键词一路；
- ``hybrid``       三路 RRF 融合（线上实际走的路径）。

指标是「召回是否命中预期文档」：``top1`` / ``top3`` 命中率与 ``MRR``
（平均倒数排名）。语料只有 8 篇文档，这个评测只能验证**有没有退步**，
不能当作通用检索质量的结论；改切块、改阈值、换 embedding 模型时先跑它。

脚本只读集合，不写库；集合不存在或为空会直接报错退出。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time

from app.config import get_settings
from app.knowledge.embedding import DashScopeEmbedder
from app.knowledge.fusion import rrf_fuse
from app.knowledge.store import ROUTE_BM25_BODY, ROUTE_BM25_TITLE, ROUTE_DENSE
from scripts.build_kb import build_store

# (问题, 预期 doc_id, 说明)：doc_id 是 docs/knowledge 下的文件名（不含扩展名）
CASES: list[tuple[str, str, str]] = [
    ("人工智能实验室能容纳多少人", "ai-lab", "语义 + 数字关键词"),
    ("六轴机械臂使用要注意什么", "robot-lab", "专有名词，BM25 有优势"),
    ("3D 打印机怎么通风", "robot-lab", "型号/缩写混排"),
    ("预约需要提前多久提交", "lab-handbook", "规则类短问句"),
    ("取消预约有什么限制", "booking-faq", "FAQ 标题直接命中"),
    ("设备损坏要赔多少钱", "equipment-guide", "口语化问法，语义占优"),
    ("实验室着火怎么处理", "safety-and-emergency", "口语化 + 关键词"),
    ("云计算实验室怎么备份数据", "cloud-lab", "文档专属动词"),
    ("软件工程实验室离场要做什么", "se-lab", "章节标题命中"),
    ("进入实验室需要什么安全培训", "safety-and-emergency", "跨文档干扰项"),
]

MODES = {
    "dense": [ROUTE_DENSE],
    "bm25_body": [ROUTE_BM25_BODY],
    "bm25_title": [ROUTE_BM25_TITLE],
    "hybrid": [ROUTE_DENSE, ROUTE_BM25_BODY, ROUTE_BM25_TITLE],
}


def _rank(docs: list[str], expected: str) -> int | None:
    """返回预期文档在排序里的名次（1 起），没出现返回 None。"""
    try:
        return docs.index(expected) + 1
    except ValueError:
        return None


def _unique(docs: list[str]) -> list[str]:
    """按文档去重：同一篇文档命中多个块时只保留最靠前的那次。

    评测关心的是「有没有找到对的文档」，不关心一篇文档贡献了几个块；
    不去重会让 top3 被同一篇文档的多个块占满，命中率看起来虚低。
    """
    seen: set[str] = set()
    ordered: list[str] = []
    for doc in docs:
        if doc not in seen:
            seen.add(doc)
            ordered.append(doc)
    return ordered


def _metrics(ranks: list[int | None]) -> dict[str, float]:
    total = len(ranks)
    top1 = sum(1 for r in ranks if r == 1)
    top3 = sum(1 for r in ranks if r is not None and r <= 3)
    mrr = sum(1 / r for r in ranks if r is not None) / total if total else 0.0
    return {
        "top1": top1 / total if total else 0.0,
        "top3": top3 / total if total else 0.0,
        "mrr": mrr,
    }


async def run(top_k: int, as_json: str | None) -> None:
    settings = get_settings()
    embedder = DashScopeEmbedder(settings)
    store = build_store(settings)
    try:
        if not await store.has_collection():
            raise SystemExit(f"集合 {settings.kb_collection} 不存在，请先运行 scripts.build_kb")
        total_chunks = await store.count()
        if total_chunks == 0:
            raise SystemExit(f"集合 {settings.kb_collection} 为空，请先运行 scripts.build_kb")

        print(f"集合 {settings.kb_collection}：{total_chunks} 块")
        print(f"模型 {settings.kb_embedding_model} / 维度 {settings.kb_embedding_dim}")
        print(f"召回 {settings.kb_recall_k} 条/路，融合 RRF k={settings.kb_rrf_k}，评测 top{top_k}")
        print()

        ranks: dict[str, list[int | None]] = {name: [] for name in MODES}
        rows: list[dict[str, object]] = []
        elapsed: list[float] = []

        for question, expected, note in CASES:
            started = time.perf_counter()
            vectors = await embedder.embed([question])
            route_hits = store._search_routes_sync(vectors[0], question)  # 评测要看单路，故用内部方法
            elapsed.append((time.perf_counter() - started) * 1000)

            line: dict[str, object] = {"question": question, "expected": expected, "note": note}
            for mode, routes in MODES.items():
                if len(routes) == 1:
                    hits = route_hits[routes[0]][:top_k]
                else:
                    hits = rrf_fuse({name: route_hits[name] for name in routes}, k=settings.kb_rrf_k, top_k=top_k)
                docs = _unique([str(hit["doc_id"]) for hit in hits])
                rank = _rank(docs, expected)
                ranks[mode].append(rank)
                line[mode] = {"rank": rank, "docs": docs}

            print(f"Q {question}")
            print(f"  预期 {expected}（{note}）")
            for mode in MODES:
                info = line[mode]
                assert isinstance(info, dict)
                rank = info["rank"]
                docs = ", ".join(info["docs"])  # type: ignore[arg-type]
                rank_text = "-" if rank is None else str(rank)
                mark = "✓" if rank == 1 else ("·" if rank else "✗")
                print(f"  {mark} {mode:10s} {rank_text:>3s}  {docs}")
            print()
            rows.append(line)

        print("=" * 60)
        summary = {}
        for mode in MODES:
            metrics = _metrics(ranks[mode])
            summary[mode] = metrics
            print(
                f"{mode:10s} top1 {metrics['top1']:.2f}  top3 {metrics['top3']:.2f}  MRR {metrics['mrr']:.3f}"
            )
        print()
        print(f"单次查询（含 embedding）耗时：均值 {sum(elapsed) / len(elapsed):.0f} ms，最大 {max(elapsed):.0f} ms")

        if as_json:
            payload = {
                "collection": settings.kb_collection,
                "chunks": total_chunks,
                "cases": rows,
                "summary": summary,
            }
            with open(as_json, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
            print(f"明细已写入 {as_json}")
    finally:
        store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="对比单路召回与 RRF 融合的命中率")
    parser.add_argument("--top-k", type=int, default=3, help="每种口径截断到前几条，默认 3")
    parser.add_argument("--json", dest="as_json", default=None, help="把明细写成 JSON 文件")
    args = parser.parse_args()
    if args.top_k < 1:
        raise SystemExit("--top-k 必须 >= 1")
    asyncio.run(run(args.top_k, args.as_json))


if __name__ == "__main__":
    main()
