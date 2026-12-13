r"""离线建知识库：读 docs/knowledge/*.md → 切块 → embedding → Milvus。

用法（在 backend 下）：

    python -m scripts.build_kb --dry-run
    python -m scripts.build_kb              # 全量重建（先删集合再建）
    python -m scripts.build_kb --keep       # 增量：按 chunk_id 覆盖写，不动其它块

全量重建是默认行为：语料可能变短，只覆盖写会残留上一次的旧块，检索时就
可能命中已经删掉的内容。块只有几十块，重建也就几秒。
"""

from __future__ import annotations

import argparse
import asyncio
import time
from pathlib import Path

from app.config import get_settings
from app.knowledge.chunking import parse_markdown
from app.knowledge.embedding import DashScopeEmbedder
from app.knowledge.store import MilvusKbStore


def load_docs(docs_path: Path) -> list[tuple[str, str, str]]:
    """读取语料目录下全部 .md，返回 (doc_id, 标题, 正文)。

    doc_id 用文件名（不含扩展名），保证稳定；标题优先取正文第一个一级标题，
    没有一级标题时退回文件名。README.md 是目录说明、不是业务语料，跳过。
    """
    docs: list[tuple[str, str, str]] = []
    for path in sorted(docs_path.glob("*.md")):
        if path.name.lower() == "readme.md":
            continue
        text = path.read_text(encoding="utf-8")
        title = path.stem
        for line in text.splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
                break
        docs.append((path.stem, title, text))
    return docs


def build_store(settings) -> MilvusKbStore:
    """按配置构造 Milvus 客户端与存储（与线上单例同一套参数）。"""
    from pymilvus import MilvusClient

    client = MilvusClient(uri=settings.milvus_uri, token=settings.milvus_token or None)
    return MilvusKbStore(
        client=client,
        collection_name=settings.kb_collection,
        dim=settings.kb_embedding_dim,
        analyzer=settings.kb_analyzer,
        bm25_params={"bm25_k1": settings.kb_bm25_k1, "bm25_b": settings.kb_bm25_b},
        recall_k=settings.kb_recall_k,
        rrf_k=settings.kb_rrf_k,
        min_similarity=settings.kb_min_similarity,
    )


async def run(args: argparse.Namespace) -> None:
    settings = get_settings()
    docs = load_docs(settings.kb_docs_path)
    if not docs:
        raise SystemExit(f"语料目录为空：{settings.kb_docs_path}")

    all_chunks = []
    for doc_id, title, text in docs:
        chunks = parse_markdown(
            text,
            doc_id=doc_id,
            doc_title=title,
            chunk_size=settings.kb_chunk_size,
            overlap=settings.kb_chunk_overlap,
        )
        all_chunks.extend(chunks)
        print(f"{doc_id:24s} {len(chunks):3d} 块")
    total_chars = sum(len(c.content) for c in all_chunks)
    print(f"合计 {len(all_chunks)} 块，约 {total_chars} 字")
    if args.dry_run:
        return

    embedder = DashScopeEmbedder(settings)
    started = time.perf_counter()
    vectors = await embedder.embed([c.content for c in all_chunks])
    print(f"向量化完成：{len(vectors)} 条，{time.perf_counter() - started:.1f}s")

    store = build_store(settings)
    try:
        if args.keep:
            print(f"增量写入集合 {settings.kb_collection}")
        else:
            # 全量重建：先删集合（连带索引与数据），避免语料改短后残留旧块
            await store.reset()
        started = time.perf_counter()
        written = await store.upsert(all_chunks, vectors)
        print(
            f"写入 {written} 块，{time.perf_counter() - started:.1f}s，"
            f"集合 {settings.kb_collection} 当前 {await store.count()} 块"
        )
    finally:
        store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="离线构建格物知识库 Milvus 集合")
    parser.add_argument("--rebuild", action="store_true", help="兼容保留：当前总是全量重建")
    parser.add_argument("--keep", action="store_true", help="增量写入，不删除已有块")
    parser.add_argument("--dry-run", action="store_true", help="只切块统计，不调用模型")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
