"""Milvus 存储层的纯单元测试：用 FakeClient 顶替 pymilvus，不连真实服务。

重点覆盖三件容易写错、又不容易在真机上发现的事：

1. 建表参数：字段、分词器、BM25 Function、两套索引必须齐全 —— 少挂一个
   Function，写进去的块就永远搜不到（BM25 那一路永远为空，还不报错）；
2. 写入前的数据整形：``title_text`` 要拼上章节路径、超长文本按字节截断、
   稀疏向量不许手写；
3. 三路召回的降级与融合：单路失败要能继续，三路全挂才报错，融合顺序与
   ``routes`` 标记要能说清「这块是被哪几路召回」。
"""

from __future__ import annotations

from typing import Any

import pytest

pymilvus = pytest.importorskip("pymilvus")

from app.knowledge.chunking import Chunk  # noqa: E402
from app.knowledge.fusion import rrf_fuse  # noqa: E402
from app.knowledge.store import (  # noqa: E402
    KbStoreError,
    MilvusKbStore,
    _title_text,
)

DIM = 4


def _vec(seed: float) -> list[float]:
    return [seed + i / 10 for i in range(DIM)]


class _SchemaStub:
    def __init__(self, **kwargs: Any):
        self.kwargs = kwargs
        self.fields: list[dict[str, Any]] = []
        self.functions: list[Any] = []

    def add_field(self, **kwargs: Any) -> None:
        self.fields.append(kwargs)

    def add_function(self, function: Any) -> None:
        self.functions.append(function)


class _IndexStub:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def add_index(self, **kwargs: Any) -> None:
        self.entries.append(kwargs)


class FakeClient:
    """只实现 MilvusKbStore 用到的那几个方法。"""

    def __init__(
        self,
        *,
        exists: bool = False,
        dim: int = DIM,
        count: int = 0,
        search_results: dict[str, Any] | None = None,
        dim_found: bool = True,
    ):
        self.exists = exists
        self.dim = dim
        self._count = count
        self._search_results = search_results or {}
        self._dim_found = dim_found
        self.created: dict[str, Any] | None = None
        self.loaded: list[str] = []
        self.upserted: list[dict[str, Any]] = []
        self.dropped: list[str] = []
        self.search_calls: list[dict[str, Any]] = []
        self.closed = False

    # ---- 建表 ----
    def create_schema(self, **kwargs: Any) -> _SchemaStub:
        return _SchemaStub(**kwargs)

    def prepare_index_params(self) -> _IndexStub:
        return _IndexStub()

    def create_collection(self, **kwargs: Any) -> None:
        self.created = kwargs
        self.exists = True

    def load_collection(self, collection_name: str) -> None:
        self.loaded.append(collection_name)

    def has_collection(self, collection_name: str) -> bool:
        return self.exists

    def drop_collection(self, collection_name: str) -> None:
        self.dropped.append(collection_name)
        self.exists = False

    def describe_collection(self, collection_name: str) -> dict[str, Any]:
        fields: list[dict[str, Any]] = []
        if self._dim_found:
            fields.append({"name": "dense", "params": {"dim": self.dim}})
        return {"fields": fields}

    # ---- 读写 ----
    def query(self, collection_name: str, filter: str = "", output_fields: list[str] | None = None):
        return [{"count(*)": self._count}]

    def upsert(self, collection_name: str, data: list[dict[str, Any]]) -> None:
        self.upserted.extend(data)
        self._count = len(self.upserted)

    def search(
        self,
        collection_name: str,
        data: list[Any],
        anns_field: str,
        search_params: dict[str, Any],
        limit: int,
        output_fields: list[str],
    ):
        self.search_calls.append(
            {
                "anns_field": anns_field,
                "data": data,
                "search_params": search_params,
                "limit": limit,
                "output_fields": output_fields,
            }
        )
        result = self._search_results.get(anns_field, [])
        if callable(result):
            result = result()
        return [result]

    def close(self) -> None:
        self.closed = True


def _hit(chunk_id: str, doc_id: str, distance: float) -> dict[str, Any]:
    return {
        "id": chunk_id,
        "distance": distance,
        "entity": {
            "chunk_id": chunk_id,
            "doc_id": doc_id,
            "doc_title": "文档",
            "section": "章节",
            "content": f"内容-{chunk_id}",
        },
    }


def _boom(message: str):
    """返回一个「一调用就抛 MilvusException」的桩，模拟某一路检索失败。"""

    def raiser():
        raise pymilvus.exceptions.MilvusException(message)

    return raiser


def _store(client: FakeClient, **kwargs: Any) -> MilvusKbStore:
    params = {"client": client, "collection_name": "gewu_test", "dim": DIM, "recall_k": 5, "min_similarity": 0.2}
    params.update(kwargs)
    return MilvusKbStore(**params)  # type: ignore[arg-type]


# ---- 建表 ----


async def test_ensure_collection_declares_fields_functions_and_indexes():
    client = FakeClient()
    await _store(client).ensure_collection()

    assert client.created is not None
    schema: _SchemaStub = client.created["schema"]
    names = [field["field_name"] for field in schema.fields]
    assert names == [
        "chunk_id",
        "doc_id",
        "doc_title",
        "section",
        "content",
        "title_text",
        "dense",
        "sparse_content",
        "sparse_title",
    ]
    assert schema.fields[0]["is_primary"] is True
    # 两个文本字段都要开分词器，否则 BM25 那两路永远召回不到东西
    for field in schema.fields:
        if field["field_name"] in {"content", "title_text"}:
            assert field["enable_analyzer"] is True
            assert field["analyzer_params"] == {"type": "chinese"}

    assert len(schema.functions) == 2
    outputs = {function.output_field_names[0] for function in schema.functions}
    assert outputs == {"sparse_content", "sparse_title"}

    indexes = {entry["field_name"]: entry for entry in client.created["index_params"].entries}
    assert indexes["dense"]["index_type"] == "HNSW"
    assert indexes["dense"]["metric_type"] == "COSINE"
    for field in ("sparse_content", "sparse_title"):
        assert indexes[field]["index_type"] == "SPARSE_INVERTED_INDEX"
        assert indexes[field]["metric_type"] == "BM25"
    assert client.created["consistency_level"] == "Strong"
    assert client.loaded == ["gewu_test"]


async def test_ensure_collection_rejects_dim_mismatch():
    client = FakeClient(exists=True, dim=8)
    with pytest.raises(KbStoreError, match="维度"):
        await _store(client).ensure_collection()


async def test_ensure_collection_requires_dense_field():
    client = FakeClient(exists=True, dim_found=False)
    with pytest.raises(KbStoreError, match="dense"):
        await _store(client).ensure_collection()


async def test_ensure_collection_is_idempotent():
    client = FakeClient(exists=True)
    await _store(client).ensure_collection()
    assert client.created is None
    assert client.loaded == []


async def test_drop_is_idempotent():
    missing = FakeClient(exists=False)
    await _store(missing).drop()
    assert missing.dropped == []

    present = FakeClient(exists=True)
    await _store(present).drop()
    assert present.dropped == ["gewu_test"]


# ---- 写入 ----


async def test_upsert_builds_rows_without_sparse_vectors():
    client = FakeClient()
    chunks = [
        Chunk("booking-faq", "预约 FAQ", "取消与违约", "开始前 12 小时可免费取消", 0),
        Chunk("lab-handbook", "手册", "预约规则", "需提前一天预约", 1),
    ]
    written = await _store(client).upsert(chunks, [_vec(1), _vec(2)])

    assert written == 2
    first = client.upserted[0]
    assert first["chunk_id"] == "booking-faq#000"
    # 标题路要能按「文档名 + 章节」命中
    assert first["title_text"] == "预约 FAQ 取消与违约"
    assert first["dense"] == _vec(1)
    assert "sparse_content" not in first and "sparse_title" not in first


async def test_upsert_clips_text_by_bytes():
    client = FakeClient()
    chunk = Chunk("doc", "标题", "章节", "长" * 5000, 0)
    await _store(client).upsert([chunk], [_vec(1)])

    content = client.upserted[0]["content"]
    assert len(content.encode("utf-8")) <= 4000
    # 按字节截断不能切坏字符
    assert content.endswith("长")


async def test_upsert_rejects_mismatched_lengths():
    client = FakeClient()
    with pytest.raises(KbStoreError, match="不一致"):
        await _store(client).upsert([Chunk("d", "T", "s", "x", 0)], [_vec(1), _vec(2)])


async def test_upsert_rejects_wrong_vector_dim():
    client = FakeClient()
    with pytest.raises(KbStoreError, match="维度"):
        await _store(client).upsert([Chunk("d", "T", "s", "x", 0)], [[0.1, 0.2]])


async def test_upsert_batches_large_writes(monkeypatch):
    from app.knowledge import store as store_module

    monkeypatch.setattr(store_module, "_INSERT_BATCH", 2)
    client = FakeClient()
    chunks = [Chunk("d", "T", "s", f"x{i}", i) for i in range(3)]
    await _store(client).upsert(chunks, [_vec(i) for i in range(3)])
    assert len(client.upserted) == 3


# ---- 计数与检索 ----


async def test_count_returns_zero_when_collection_missing():
    assert await _store(FakeClient(exists=False)).count() == 0


async def test_search_fuses_three_routes_and_marks_routes():
    client = FakeClient(
        exists=True,
        count=3,
        search_results={
            "dense": [_hit("a#000", "a", 0.9), _hit("b#000", "b", 0.8)],
            "sparse_content": [_hit("b#000", "b", 3.1), _hit("c#000", "c", 2.5)],
            "sparse_title": [_hit("b#000", "b", 2.0)],
        },
    )
    hits = await _store(client).search(_vec(1), "预约规则")

    # b 被三路同时命中，必然排第一
    assert hits[0]["doc_id"] == "b"
    assert set(hits[0]["routes"]) == {"dense", "bm25_body", "bm25_title"}
    # 三路都命中但语义路排第二，拿不满「三路都第一」的分母
    assert hits[0]["similarity"] == pytest.approx(0.9946, abs=1e-4)
    assert {hit["doc_id"] for hit in hits[1:]} == {"a", "c"}
    # 语义路传向量、BM25 两路传原文
    calls = {call["anns_field"]: call for call in client.search_calls}
    assert calls["dense"]["data"] == [_vec(1)]
    assert calls["sparse_content"]["data"] == ["预约规则"]
    assert calls["sparse_content"]["search_params"] == {"metric_type": "BM25"}


async def test_search_dense_route_filters_by_min_similarity():
    client = FakeClient(
        exists=True,
        count=1,
        search_results={
            "dense": [_hit("a#000", "a", 0.9), _hit("low#000", "low", 0.05)],
            "sparse_content": _boom("bm25 down"),
            "sparse_title": _boom("bm25 down"),
        },
    )
    hits = await _store(client).search(_vec(1), "预约规则")
    assert [hit["doc_id"] for hit in hits] == ["a"]


async def test_search_degrades_when_one_route_fails():
    client = FakeClient(
        exists=True,
        count=1,
        search_results={
            "dense": _boom("dense down"),
            "sparse_content": [_hit("b#000", "b", 3.1)],
            "sparse_title": [_hit("b#000", "b", 2.0)],
        },
    )
    hits = await _store(client).search(_vec(1), "预约规则")
    assert hits[0]["doc_id"] == "b"
    assert "dense" not in hits[0]["routes"]


async def test_search_raises_when_all_routes_fail():
    def boom():
        raise pymilvus.exceptions.MilvusException("down")

    client = FakeClient(
        exists=True, count=1, search_results={"dense": boom, "sparse_content": boom, "sparse_title": boom}
    )
    with pytest.raises(KbStoreError, match="三路召回全部失败"):
        await _store(client).search(_vec(1), "预约规则")


async def test_search_rejects_wrong_vector_dim():
    with pytest.raises(KbStoreError, match="维度"):
        await _store(FakeClient(exists=True, count=1)).search([0.1, 0.2], "预约规则")


async def test_search_returns_empty_for_blank_query():
    client = FakeClient(exists=True, count=1)
    assert await _store(client).search(_vec(1), "   ") == []
    assert client.search_calls == []


async def test_search_requires_existing_collection():
    with pytest.raises(KbStoreError, match="不存在"):
        await _store(FakeClient(exists=False)).search(_vec(1), "预约规则")


async def test_search_returns_empty_when_collection_is_empty():
    client = FakeClient(exists=True, count=0)
    assert await _store(client).search(_vec(1), "预约规则") == []


# ---- 小工具 ----


def test_title_text_joins_doc_and_section():
    assert _title_text(Chunk("d", "文档", "章节", "x", 0)) == "文档 章节"


def test_rrf_fuse_orders_by_route_agreement():
    dense = [{"chunk_id": "a", "doc_id": "a", "content": "1"}, {"chunk_id": "b", "doc_id": "b", "content": "2"}]
    bm25 = [{"chunk_id": "b", "doc_id": "b", "content": "2"}]
    fused = rrf_fuse({"dense": dense, "bm25_body": bm25}, k=60)
    assert [hit["chunk_id"] for hit in fused] == ["b", "a"]
