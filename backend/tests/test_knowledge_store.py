"""Milvus 集合集成测试：**需要真机**，默认跳过。

设置环境变量后运行（建议在能连通 Milvus 的机器上做回归）：

    $env:GEWU_TEST_MILVUS_URI='http://192.168.150.102:19530'
    .\\.venv\\Scripts\\python.exe -m pytest tests/test_knowledge_store.py -v

用例会在该实例上建一个 ``gewu_test`` 集合，结束后删除 —— 不要指向生产
集合名，也不要和线上共享实例时跑并发建库。没配环境变量时整组跳过，
CI 里不需要 Milvus 也能全绿。
"""

import os

import pytest

pytest.importorskip("pymilvus", reason="需要 pymilvus")

from pymilvus import MilvusClient  # noqa: E402

from app.knowledge.chunking import Chunk  # noqa: E402
from app.knowledge.store import KbStoreError, MilvusKbStore  # noqa: E402

URI = os.getenv("GEWU_TEST_MILVUS_URI")
COLLECTION = os.getenv("GEWU_TEST_MILVUS_COLLECTION", "gewu_test")
pytestmark = pytest.mark.skipif(not URI, reason="未设置 GEWU_TEST_MILVUS_URI")


def _vec(seed: int, dim: int = 1024) -> list[float]:
    return [((seed + i) % 7) / 7.0 for i in range(dim)]


def _chunks() -> list[Chunk]:
    return [
        Chunk("booking-faq", "预约 FAQ", "取消与违约", "开始前 12 小时可免费取消，逾期算违约", 0),
        Chunk("lab-handbook", "实验室手册", "预约规则", "预约需提前一天提交，单次最长 4 小时", 1),
    ]


@pytest.fixture
async def store():
    client = MilvusClient(uri=URI)
    kb = MilvusKbStore(client=client, collection_name=COLLECTION, dim=1024, recall_k=5, min_similarity=0.0)
    await kb.reset()
    yield kb
    await kb.drop()
    client.close()


async def test_upsert_and_count(store):
    written = await store.upsert(_chunks(), [_vec(1), _vec(2)])
    assert written == 2
    assert await store.count() == 2


async def test_reset_clears_collection(store):
    await store.upsert(_chunks(), [_vec(1), _vec(2)])
    await store.reset()
    assert await store.count() == 0


async def test_semantic_route_finds_nearest(store):
    await store.upsert(_chunks(), [_vec(1), _vec(2)])
    hits = await store.search(_vec(2), "无意义查询", top_k=2)
    assert hits
    assert hits[0]["doc_id"] == "lab-handbook"
    assert "dense" in hits[0]["routes"]


async def test_bm25_route_matches_keyword(store):
    """BM25 那一路要能靠「违约」这种字面词把正确答案捞出来。"""
    await store.upsert(_chunks(), [_vec(1), _vec(2)])
    hits = await store.search(_vec(1), "逾期违约怎么算", top_k=2)
    assert hits[0]["doc_id"] == "booking-faq"
    assert "bm25_body" in hits[0]["routes"]


async def test_title_route_matches_section(store):
    """标题路：正文里没有「取消与违约」，但章节名就是它。"""
    await store.upsert(_chunks(), [_vec(1), _vec(2)])
    hits = await store.search(_vec(2), "取消与违约", top_k=2)
    assert any("bm25_title" in hit["routes"] for hit in hits)


async def test_fused_hits_are_sorted(store):
    await store.upsert(_chunks(), [_vec(1), _vec(2)])
    hits = await store.search(_vec(1), "预约", top_k=2)
    scores = [hit["score"] for hit in hits]
    assert scores == sorted(scores, reverse=True)


async def test_dim_mismatch_is_reported(store):
    await store.upsert(_chunks(), [_vec(1), _vec(2)])
    wrong = MilvusKbStore(client=store.client, collection_name=COLLECTION, dim=512)
    with pytest.raises(KbStoreError, match="维度"):
        await wrong.ensure_collection()
