"""知识库检索接口。"""

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from pymilvus.exceptions import MilvusException

from app.api.deps import get_current_user, get_knowledge_service
from app.core.result import Result
from app.knowledge.embedding import EmbeddingError
from app.knowledge.store import KbStoreError
from app.schemas.knowledge import KnowledgeHitOut, KnowledgeSearchRequest
from app.services.knowledge_service import IndexEmptyError, KnowledgeService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])


# POST /api/knowledge/search 语义 + 关键词混合检索
# 需要登录；返回按融合相关度倒序的片段，附文档名与章节，便于回答里标出处。
# 503 = 集合为空或 Milvus 不可用；502 = 嵌入服务异常。
@router.post(
    "/search",
    response_model=Result[list[KnowledgeHitOut]],
    summary="知识库混合检索",
    description="语义向量 + 正文 BM25 + 标题 BM25 三路召回，RRF 融合后返回带出处的片段。",
)
async def search_knowledge(
    body: KnowledgeSearchRequest,
    _user=Depends(get_current_user),
    service: KnowledgeService = Depends(get_knowledge_service),
) -> Result[list[KnowledgeHitOut]]:
    """混合检索知识库，返回最相关的若干片段。"""
    try:
        hits = await service.search(body.query, top_k=body.top_k)
    except IndexEmptyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except EmbeddingError as exc:
        logger.warning("%s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY, detail="检索服务暂时不可用"
        ) from exc
    except (MilvusException, KbStoreError) as exc:
        logger.warning("知识库存储不可用：%s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="知识库暂时不可用，请稍后再试"
        ) from exc
    return Result.ok(hits)
