"""Milvus 向量存储：集合生命周期、批量写入、三路召回 + RRF 融合。

导读：这是 RAG 链路的第三步。上游是 chunking 切出的块与 embedding 给的
向量，下游是 knowledge_service 与对话里的 search_knowledge 工具。
- Milvus：专用向量数据库，集合（collection）≈ 关系库的表，字段先声明、向量
  维度建表时就定死；
- dense（稠密向量）：百炼 text-embedding-v3 给的 1024 维浮点向量，代表语义，
  查「意思相近」的内容；
- sparse（稀疏向量）+ BM25：Milvus 3 自带全文检索能力——给文本字段开分词器
  （``enable_analyzer=True``）、挂一个 BM25 Function，Milvus 会自己把文本转成
  稀疏向量并建倒排索引；查询时直接传原始文本，不用外部模型。它能补上语义
  检索的短板：专有名词、型号、条款编号这类「字面必须对上」的内容；
- 三路召回：语义一路 + 正文 BM25 一路 + 标题/章节 BM25 一路，各自取回候选
  后用 RRF 融合（见 :mod:`app.knowledge.fusion`），被多路同时命中的块排前面；
- 为什么不用 Milvus 内置的 hybrid_search：RRF 放在应用层能拿到每一路的原始
  分数与「命中哪几路」，便于排障和答辩展示，也方便在没有 Milvus 的环境里
  单测融合逻辑；三路各一次检索，几十毫秒级别，代价可以接受。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from pymilvus import DataType, Function, FunctionType, MilvusClient, MilvusException

from app.knowledge.chunking import Chunk
from app.knowledge.fusion import DEFAULT_RRF_K, rrf_fuse

logger = logging.getLogger(__name__)

# 路名：同时用于 Milvus 的字段名后缀、融合结果里的 routes、
# 以及冒烟脚本的打印，改这里一处就能全局生效
ROUTE_DENSE = "dense"
ROUTE_BM25_BODY = "bm25_body"
ROUTE_BM25_TITLE = "bm25_title"

# VARCHAR 的 max_length 单位是「字节」不是「字」：中文一个字 3 字节，
# 500 字的块最多约 1500 字节，留足余量即可
_MAX_CONTENT_BYTES = 4000
_MAX_TITLE_BYTES = 1024
_MAX_SECTION_BYTES = 512
_MAX_NAME_BYTES = 128
_MAX_CHUNK_ID_BYTES = 96

# 一次 insert 的行数：块只有几十上百条，200 一批既能压住请求体，
# 又不会因为单批太大而超时
_INSERT_BATCH = 200

# 这些异常都当作「知识库暂时不可用」处理：MilvusException 覆盖服务端报错，
# OSError 覆盖连不上/网络中断
_ROUTE_ERRORS: tuple[type[BaseException], ...] = (MilvusException, OSError)


class KbStoreError(RuntimeError):
    """集合不存在、维度不符、返回结构异常等存储层错误。"""


class MilvusKbStore:
    """Milvus 版知识库存储。

    调用约定：pymilvus 的 ``MilvusClient`` 是同步客户端，而本项目是异步
    FastAPI；所有客户端调用都通过 :meth:`_call` 丢到线程池执行，避免阻塞
    事件循环（否则一次检索就会卡住整个进程，连登录/预约接口一起变慢）。
    """

    def __init__(
        self,
        client: MilvusClient,
        collection_name: str = "gewu_kb",
        dim: int = 1024,
        analyzer: str = "chinese",
        bm25_params: dict[str, Any] | None = None,
        recall_k: int = 20,
        rrf_k: int = DEFAULT_RRF_K,
        min_similarity: float = 0.20,
    ):
        # dim 必须与 embedding 的 kb_embedding_dim 一致；它是集合的硬约束，
        # 不是「参考值」——对不上时写入会失败，或者更糟：读出来全错
        self.client = client
        self.collection_name = collection_name
        self.dim = dim
        self.analyzer = analyzer
        self.bm25_params = bm25_params or {
            "inverted_index_algo": "DAAT_MAXSCORE",
            "bm25_k1": 1.2,
            "bm25_b": 0.75,
        }
        # 每路召回多少条候选：候选越多融合越稳，但 BM25 的短查询在长尾上
        # 噪声也越多；20 是参考项目实测够用的值
        self.recall_k = recall_k
        self.rrf_k = rrf_k
        # 只用来过滤语义路：BM25 分数不可跨查询比较，不能套同一个阈值
        self.min_similarity = min_similarity

    # ---- 异步适配 ----
    async def _call(self, func, *args, **kwargs):
        """把同步的 pymilvus 调用丢进线程池。"""
        return await asyncio.to_thread(func, *args, **kwargs)

    def close(self) -> None:
        """关闭底层客户端连接（进程退出时调用）。"""
        try:
            self.client.close()
        except Exception:  # noqa: BLE001 - 关闭失败不该影响退出流程
            logger.warning("关闭 Milvus 客户端失败", exc_info=True)

    # ---- 集合 ----
    async def ensure_collection(self) -> None:
        """集合不存在就按既定 schema 建；存在就校验维度。"""
        await self._call(self._ensure_collection_sync)

    def _ensure_collection_sync(self) -> None:
        if self._has_collection():
            self._check_dim()
            return
        client = self.client
        schema = client.create_schema(auto_id=False, enable_dynamic_field=False)

        # 主键沿用 chunking.Chunk.chunk_id（doc_id#001）：同一篇文档重跑
        # build_kb 得到的 id 不变，upsert 才能做到「改哪篇只动哪篇」
        schema.add_field(
            field_name="chunk_id", datatype=DataType.VARCHAR, max_length=_MAX_CHUNK_ID_BYTES, is_primary=True
        )
        schema.add_field(field_name="doc_id", datatype=DataType.VARCHAR, max_length=_MAX_NAME_BYTES)
        schema.add_field(field_name="doc_title", datatype=DataType.VARCHAR, max_length=_MAX_SECTION_BYTES)
        schema.add_field(field_name="section", datatype=DataType.VARCHAR, max_length=_MAX_SECTION_BYTES)
        # 正文与标题都开分词器 + 挂 BM25 Function：Milvus 写入时自动生成
        # sparse_content / sparse_title，我们不手写稀疏向量
        schema.add_field(
            field_name="content",
            datatype=DataType.VARCHAR,
            max_length=_MAX_CONTENT_BYTES,
            enable_analyzer=True,
            analyzer_params={"type": self.analyzer},
        )
        schema.add_field(
            field_name="title_text",
            datatype=DataType.VARCHAR,
            max_length=_MAX_TITLE_BYTES,
            enable_analyzer=True,
            analyzer_params={"type": self.analyzer},
        )
        schema.add_field(field_name="dense", datatype=DataType.FLOAT_VECTOR, dim=self.dim)
        schema.add_field(field_name="sparse_content", datatype=DataType.SPARSE_FLOAT_VECTOR)
        schema.add_field(field_name="sparse_title", datatype=DataType.SPARSE_FLOAT_VECTOR)

        # Function：告诉 Milvus「文本字段 → 稀疏向量」的自动转换规则。
        # 每个文本字段配一个 BM25 function，一个 function 只能有一进一出
        schema.add_function(
            Function(
                name="bm25_content",
                input_field_names=["content"],
                output_field_names=["sparse_content"],
                function_type=FunctionType.BM25,
            )
        )
        schema.add_function(
            Function(
                name="bm25_title",
                input_field_names=["title_text"],
                output_field_names=["sparse_title"],
                function_type=FunctionType.BM25,
            )
        )

        index_params = client.prepare_index_params()
        # 语义路：HNSW + COSINE，M/efConstruction 取参考项目的实测值
        index_params.add_index(
            field_name="dense",
            index_type="HNSW",
            metric_type="COSINE",
            params={"M": 16, "efConstruction": 200},
        )
        # BM25 两路：倒排索引 + BM25 度量，参数与 Milvus 文档推荐一致
        for sparse_field in ("sparse_content", "sparse_title"):
            index_params.add_index(
                field_name=sparse_field,
                index_type="SPARSE_INVERTED_INDEX",
                metric_type="BM25",
                params=dict(self.bm25_params),
            )

        client.create_collection(
            collection_name=self.collection_name,
            schema=schema,
            index_params=index_params,
            # Strong：建/写之后立刻可查，离线建库后马上冒烟不会读到旧状态
            consistency_level="Strong",
        )
        client.load_collection(collection_name=self.collection_name)

    def _has_collection(self) -> bool:
        try:
            return bool(self.client.has_collection(self.collection_name))
        except _ROUTE_ERRORS as exc:  # pragma: no cover - 真连不上时才会走到
            raise KbStoreError(f"无法连接 Milvus：{exc}") from exc

    def _check_dim(self) -> None:
        """集合已存在时校验向量维度，避免「配错维度、检索全是垃圾」。"""
        info = self.client.describe_collection(self.collection_name)
        for field in info.get("fields", []):
            if field.get("name") != "dense":
                continue
            existing = (field.get("params") or {}).get("dim")
            if existing is not None and int(existing) != self.dim:
                raise KbStoreError(
                    f"集合 {self.collection_name} 的向量维度是 {existing}，"
                    f"与配置 kb_embedding_dim={self.dim} 不一致；"
                    "请确认 KB_EMBEDDING_DIM 后重跑 python -m scripts.build_kb"
                )
            return
        raise KbStoreError(f"集合 {self.collection_name} 里找不到 dense 字段，请重跑 python -m scripts.build_kb")

    async def has_collection(self) -> bool:
        return await self._call(self.client.has_collection, self.collection_name)

    async def drop(self) -> None:
        """删除集合；不存在时静默通过（幂等，便于反复重建）。"""
        await self._call(self._drop_sync)

    def _drop_sync(self) -> None:
        if self.client.has_collection(self.collection_name):
            self.client.drop_collection(self.collection_name)

    async def reset(self) -> None:
        """先删后建：语料可能变短，只做覆盖写会残留上一次的旧块（幽灵结果）。"""
        await self._call(self._drop_sync)
        await self.ensure_collection()

    # ---- 写入 ----
    async def upsert(self, chunks: list[Chunk], vectors: list[list[float]]) -> int:
        """按 chunk_id 幂等写入；返回写入条数。"""
        # 条数不等时 zip 会把多出来的部分静默丢掉，块与向量就此错位
        if len(chunks) != len(vectors):
            raise KbStoreError(f"块数与向量数不一致：{len(chunks)} != {len(vectors)}")
        await self.ensure_collection()
        if not chunks:
            return 0
        rows = self._build_rows(chunks, vectors)
        for start in range(0, len(rows), _INSERT_BATCH):
            batch = rows[start : start + _INSERT_BATCH]
            await self._call(self.client.upsert, collection_name=self.collection_name, data=batch)
        return len(rows)

    def _build_rows(self, chunks: list[Chunk], vectors: list[list[float]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for chunk, vector in zip(chunks, vectors, strict=True):
            if len(vector) != self.dim:
                raise KbStoreError(f"向量维度不符：{len(vector)} != {self.dim}")
            # 稀疏向量不写：它由 BM25 Function 在写入时自动生成
            rows.append(
                {
                    "chunk_id": _clip(chunk.chunk_id, _MAX_CHUNK_ID_BYTES),
                    "doc_id": _clip(chunk.doc_id, _MAX_NAME_BYTES),
                    "doc_title": _clip(chunk.doc_title, _MAX_SECTION_BYTES),
                    "section": _clip(chunk.section, _MAX_SECTION_BYTES),
                    "content": _clip(chunk.content, _MAX_CONTENT_BYTES),
                    # 标题路召回的是「文档名 + 章节路径」，正文不含标题本身；
                    # 拼在一起才能让「3D 打印机怎么通风」这类问题按章节名命中
                    "title_text": _clip(_title_text(chunk), _MAX_TITLE_BYTES),
                    "dense": list(vector),
                }
            )
        return rows

    async def count(self) -> int:
        """集合里的实体数；集合不存在时返回 0（服务层据此抛「还没建库」）。"""
        try:
            if not await self.has_collection():
                return 0
            return await self._call(self._count_sync)
        except KbStoreError:
            raise
        except _ROUTE_ERRORS as exc:
            raise KbStoreError(f"查询知识库失败：{exc}") from exc

    def _count_sync(self) -> int:
        rows = self.client.query(collection_name=self.collection_name, filter="", output_fields=["count(*)"])
        if not rows:
            return 0
        # 返回形如 [{"count(*)": 75}]
        return int(rows[0].get("count(*)", 0))

    # ---- 检索 ----
    async def search(
        self,
        vector: list[float],
        query_text: str,
        top_k: int | None = None,
    ) -> list[dict[str, Any]]:
        """三路召回 + RRF 融合，返回按相关度倒序的片段。

        Args:
            vector: 查询文本的稠密向量（1024 维）。
            query_text: 原始查询文本，BM25 两路直接用它检索。
            top_k: 融合后返回条数；``None`` 表示全部候选。

        Raises:
            KbStoreError: 三路全部失败（例如 Milvus 挂了），或模型维度不符。
        """
        if len(vector) != self.dim:
            raise KbStoreError(f"查询向量维度不符：{len(vector)} != {self.dim}")
        if not query_text.strip():
            return []
        try:
            if not await self.has_collection():
                raise KbStoreError("知识库集合不存在，请先运行 scripts.build_kb")
            if await self.count() == 0:
                return []
            route_hits = await self._call(self._search_routes_sync, vector, query_text)
        except KbStoreError:
            raise
        except _ROUTE_ERRORS as exc:
            raise KbStoreError(f"检索知识库失败：{exc}") from exc

        # 融合放最后：即使只有一路成功，RRF 也能正常归一化；
        # 三路都「查成功但没命中」是正常业务结果（空列表），不是故障
        return rrf_fuse(route_hits, k=self.rrf_k, top_k=top_k)

    def _search_routes_sync(self, vector: list[float], query_text: str) -> dict[str, list[dict[str, Any]]]:
        """同步发出三次检索，任何一路报错都降级为「这一路没结果」。"""
        output_fields = ["chunk_id", "doc_id", "doc_title", "section", "content"]
        route_hits: dict[str, list[dict[str, Any]]] = {
            ROUTE_DENSE: [],
            ROUTE_BM25_BODY: [],
            ROUTE_BM25_TITLE: [],
        }
        failed: list[str] = []

        # 语义路：传向量，COSINE 给的是相似度（越大越像），可以直接套阈值
        try:
            dense_rows = self.client.search(
                collection_name=self.collection_name,
                data=[list(vector)],
                anns_field=ROUTE_DENSE,
                search_params={"metric_type": "COSINE"},
                limit=self.recall_k,
                output_fields=output_fields,
            )
            for row in _rows(dense_rows):
                similarity = float(row.get("distance", 0.0))
                if similarity < self.min_similarity:
                    continue
                route_hits[ROUTE_DENSE].append(_hit(row, score=similarity, dense_similarity=similarity))
        except _ROUTE_ERRORS as exc:
            failed.append(f"{ROUTE_DENSE}: {exc}")
            logger.warning("语义路检索失败，本次降级：%s", exc)

        # BM25 两路：传原始文本，Milvus 用建库时的分词器自动算 BM25 分
        for route, anns_field in ((ROUTE_BM25_BODY, "sparse_content"), (ROUTE_BM25_TITLE, "sparse_title")):
            try:
                rows = self.client.search(
                    collection_name=self.collection_name,
                    data=[query_text],
                    anns_field=anns_field,
                    search_params={"metric_type": "BM25"},
                    limit=self.recall_k,
                    output_fields=output_fields,
                )
                for row in _rows(rows):
                    # BM25 分没有固定上限、也不能跨查询比较，所以不套 min_similarity
                    route_hits[route].append(_hit(row, score=float(row.get("distance", 0.0))))
            except _ROUTE_ERRORS as exc:
                failed.append(f"{route}: {exc}")
                logger.warning("%s 路检索失败，本次降级：%s", route, exc)

        if len(failed) == len(route_hits):
            raise KbStoreError("三路召回全部失败：" + "；".join(failed))
        return route_hits


def _rows(results: Any) -> list[dict[str, Any]]:
    """pymilvus 的 search 返回 ``[[hit, ...], ...]``（外层对应多个查询向量）。"""
    if not results:
        return []
    first = results[0]
    return list(first) if isinstance(first, (list, tuple)) else list(results)


def _hit(row: dict[str, Any], score: float, dense_similarity: float | None = None) -> dict[str, Any]:
    entity = row.get("entity") or {}
    return {
        "chunk_id": str(entity.get("chunk_id") or row.get("id") or ""),
        "doc_id": str(entity.get("doc_id") or ""),
        "doc_title": str(entity.get("doc_title") or ""),
        "section": str(entity.get("section") or ""),
        "content": str(entity.get("content") or ""),
        # score 是这一路的原始分，只用于排障；融合结果里的 score 会被覆盖成 RRF 分
        "route_score": score,
        "dense_similarity": dense_similarity,
    }


def _title_text(chunk: Chunk) -> str:
    """标题路用的文本：文档名 + 章节路径，去重空格。"""
    parts = [chunk.doc_title.strip(), chunk.section.strip()]
    return " ".join(part for part in parts if part)


def _clip(text: str, max_bytes: int) -> str:
    """按 UTF-8 字节数截断，别把中文字符劈成半个（Milvus 的 max_length 按字节算）。"""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    # 截到最后一个完整字符：解码时 ignore 掉尾部不完整字节
    return raw[:max_bytes].decode("utf-8", errors="ignore")
