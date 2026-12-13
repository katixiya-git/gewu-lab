"""知识库检索的请求/响应模型。"""

from pydantic import Field

from app.schemas.common import CamelModel


class KnowledgeSearchRequest(CamelModel):
    """检索入参：问题文本 + 返回条数。"""

    query: str = Field(min_length=1, max_length=500, description="检索问题")
    top_k: int | None = Field(default=None, ge=1, le=10, alias="topK")


class KnowledgeHitOut(CamelModel):
    """单条检索结果：片段正文 + 出处（文档名/章节）+ 相关度。

    字段含义（三路召回 + RRF 融合之后）：
    - ``similarity``：归一化到 (0, 1] 的融合相关度，用于展示与阈值过滤；
      三路都排第 1 的块为 1.0。它不是余弦相似度，不能跟历史数据直接比大小；
    - ``score``：原始 RRF 分（``Σ 1/(k+rank)``），同一个块被多路命中会累加，
      排障和对比检索效果时看它；
    - ``routes``：命中该块的路名，取值来自
      ``dense`` / ``bm25_body`` / ``bm25_title``，用来确认「多路召回」是否生效。
    """

    doc_id: str
    doc_title: str
    section: str
    content: str
    similarity: float
    score: float = 0.0
    routes: list[str] = Field(default_factory=list)
