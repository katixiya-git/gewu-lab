"""RRF 融合的纯函数测试：不碰 Milvus、不碰网络，只验证排序与归一化。

这层逻辑最容易在重构时被悄悄改坏——例如把 ``rank`` 从 1 改成 0、把分母
算错，接口不会报错，只是排序慢慢变差。所以这里把「几路命中」「同分怎么
排」「空路怎么算」「top_k 截断」这些行为全部钉住。
"""

import pytest

from app.knowledge.fusion import DEFAULT_RRF_K, rrf_fuse


def _hit(chunk_id: str, doc_id: str | None = None, dense: float | None = None) -> dict:
    hit = {"chunk_id": chunk_id, "doc_id": doc_id or chunk_id, "content": f"内容-{chunk_id}"}
    if dense is not None:
        hit["dense_similarity"] = dense
    return hit


def test_single_route_keeps_original_order_and_normalizes_to_one():
    fused = rrf_fuse({"dense": [_hit("a"), _hit("b"), _hit("c")]})

    assert [hit["chunk_id"] for hit in fused] == ["a", "b", "c"]
    assert fused[0]["similarity"] == 1.0
    assert fused[0]["routes"] == ["dense"]
    assert fused[0]["score"] == pytest.approx(1 / (DEFAULT_RRF_K + 1))


def test_agreement_across_routes_outranks_single_route_top():
    # b 在语义路第二、BM25 路第一；a 只在语义路第一
    fused = rrf_fuse(
        {
            "dense": [_hit("a"), _hit("b")],
            "bm25_body": [_hit("b")],
        }
    )

    assert [hit["chunk_id"] for hit in fused] == ["b", "a"]
    assert set(fused[0]["routes"]) == {"dense", "bm25_body"}
    # b 虽然两路都在，但语义路只排第二，拿不满分母（两路都第一才是 1.0）
    assert fused[0]["similarity"] == pytest.approx(0.9919, abs=1e-4)


def test_scores_accumulate_per_route():
    fused = rrf_fuse({"dense": [_hit("a")], "bm25_body": [_hit("a")], "bm25_title": [_hit("a")]}, k=60)
    expected = 3 / 61
    assert fused[0]["score"] == pytest.approx(expected)
    assert fused[0]["similarity"] == 1.0
    assert fused[0]["routes"] == ["dense", "bm25_body", "bm25_title"]


def test_empty_routes_do_not_dilute_normalization():
    # 标题路没命中：分母只按两路算，语义路第一仍是 1.0
    fused = rrf_fuse({"dense": [_hit("a")], "bm25_body": [], "bm25_title": []})
    assert fused[0]["similarity"] == 1.0
    assert fused[0]["routes"] == ["dense"]


def test_all_routes_empty_returns_empty_list():
    assert rrf_fuse({"dense": [], "bm25_body": [], "bm25_title": []}) == []
    assert rrf_fuse({}) == []


def test_top_k_truncates_after_sorting():
    fused = rrf_fuse({"dense": [_hit("a"), _hit("b"), _hit("c")]}, top_k=2)
    assert [hit["chunk_id"] for hit in fused] == ["a", "b"]


def test_ties_break_by_dense_similarity_then_chunk_id():
    # 两路各命中一个块、排名相同 → 分相同，语义相似度更高者在前
    fused = rrf_fuse(
        {
            "dense": [_hit("x", dense=0.81), _hit("y", dense=0.42)],
            "bm25_body": [_hit("y"), _hit("x")],
        }
    )
    assert [hit["chunk_id"] for hit in fused] == ["x", "y"]

    # 完全没有 dense_similarity 时按 chunk_id 字典序，保证连查两次结果一致
    tied = rrf_fuse({"bm25_body": [_hit("b"), _hit("a")]}, k=60)
    assert tied[0]["chunk_id"] == "b"
    assert rrf_fuse({"bm25_body": [_hit("b"), _hit("a")]}, k=60)[0]["chunk_id"] == "b"


def test_dense_similarity_is_preserved_when_bm25_hit_first():
    fused = rrf_fuse(
        {
            "bm25_body": [_hit("a")],
            "dense": [_hit("a", dense=0.66)],
        }
    )
    assert fused[0]["dense_similarity"] == 0.66


def test_invalid_k_raises():
    with pytest.raises(ValueError, match="k 必须"):
        rrf_fuse({"dense": [_hit("a")]}, k=0)
