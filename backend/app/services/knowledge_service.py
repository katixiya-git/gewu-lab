"""知识库检索服务：把「问题 → 向量 → 三路召回 → 融合」串起来。"""

from __future__ import annotations

from functools import lru_cache

from app.config import Settings, get_settings
from app.knowledge.embedding import DashScopeEmbedder
from app.knowledge.store import MilvusKbStore
from app.schemas.knowledge import KnowledgeHitOut


class IndexEmptyError(RuntimeError):
    """集合里没有任何块，通常是还没跑 build_kb。"""


class KnowledgeService:
    """检索服务：无请求级状态，可被并发复用。

    默认构造会复用进程级的向量库单例（见 :func:`get_kb_store`），
    不会每个请求都新建 Milvus 客户端与连接。
    """

    def __init__(
        self,
        embedder=None,
        store=None,
        settings: Settings | None = None,
    ) -> None:
        """初始化服务。

        Args:
            embedder: 向量化实现，默认百炼 ``DashScopeEmbedder``；测试可注入假实现。
            store: 向量库实现，默认复用进程单例 ``get_kb_store()``；测试可注入假实现。
            settings: 应用配置，默认读取进程单例；测试可注入以控制 topK/阈值。
        """
        self.settings = settings or get_settings()
        self.embedder = embedder or DashScopeEmbedder(self.settings)
        self.store = store or get_kb_store()

    async def search(self, query: str, top_k: int | None = None) -> list[KnowledgeHitOut]:
        """检索与问题最相关的若干片段。

        Args:
            query: 用户问题。
            top_k: 返回条数；为空时用配置里的 ``kb_top_k``。

        Returns:
            list[KnowledgeHitOut]: 按融合相关度倒序的片段，可能为空。

        Raises:
            IndexEmptyError: 集合里没有任何块（还没建库或集合名配错）。
            app.knowledge.embedding.EmbeddingError: 向量化失败。
            app.knowledge.store.KbStoreError: Milvus 不可用、维度不符等。
        """
        if await self.store.count() == 0:
            raise IndexEmptyError("知识库为空，请先运行 scripts.build_kb")
        vectors = await self.embedder.embed([query])
        # 向量给语义路、原文给 BM25 两路：BM25 必须拿到原始查询文本才能分词，
        # 只给向量它无从下手
        hits = await self.store.search(
            vectors[0],
            query,
            top_k=self.settings.kb_top_k if top_k is None else top_k,
        )
        return [KnowledgeHitOut(**hit) for hit in hits]


@lru_cache
def get_kb_store() -> MilvusKbStore:
    """进程内复用一个 ``MilvusKbStore``（含 pymilvus 客户端）。

    pymilvus 的客户端内部维护 gRPC 连接池，可并发复用；如果每次
    ``KnowledgeService()`` 都新建一个，请求越密集连接越容易堆积。
    因此这里用 ``lru_cache`` 做进程单例，退出时由
    :func:`close_kb_store` 关闭；测试需要替换时注入 ``store=`` 或调用
    ``get_kb_store.cache_clear()``。
    """
    from pymilvus import MilvusClient

    settings = get_settings()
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


def close_kb_store() -> None:
    """关闭进程级 Milvus 客户端（应用退出时调用）；未创建过则什么都不做。"""
    if get_kb_store.cache_info().currsize == 0:
        return
    store = get_kb_store()
    store.close()
    get_kb_store.cache_clear()
