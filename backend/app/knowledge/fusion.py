"""多路召回融合：用 RRF（Reciprocal Rank Fusion）把几路检索结果合成一个排名。

导读：这是「多路召回」的最后一步。上游是 Milvus 里三路各自排好序的候选
（语义向量、正文 BM25、标题 BM25），下游是 knowledge_service 与对话里的
search_knowledge 工具。
- 为什么不能直接把分数加起来：三路的分数量纲完全不同——余弦相似度在
  0~1 之间，BM25 分数可以到几十且随查询长度漂移，直接相加等于让分数量级
  大的那一路独裁；
- 为什么用 RRF：它只看「排第几」，不看分数本身，公式
  ``score(d) = Σ 1 / (k + rank(d))``，k 通常取 60（原论文经验值），于是
  不同量纲的分数天然可比；被多路同时召回的块会累加，这正是我们要的
  「多路投票」；
- 为什么是纯函数：不碰网络、不碰 Milvus，方便单测；store 只负责把三路
  结果按顺序喂进来。
"""

from __future__ import annotations

from typing import Any

# RRF 的平滑常数：k 越大，排名靠前的块之间差距越小、长尾越容易被捞上来。
# 60 是原论文（Cormack et al., 2009）的推荐值，也是 Milvus/Elasticsearch
# 等实现的默认值，不打算在这里调参。
DEFAULT_RRF_K = 60


def rrf_fuse(
    route_hits: dict[str, list[dict[str, Any]]],
    k: int = DEFAULT_RRF_K,
    top_k: int | None = None,
) -> list[dict[str, Any]]:
    """把多路召回结果融合成一个按相关度倒序的列表。

    Args:
        route_hits: 路名 → 该路已按相关度倒序的命中列表；每条命中至少要有
            ``chunk_id``，其余字段（doc_id/doc_title/section/content 等）会被
            原样带到融合结果里。空列表表示这一路没召回任何东西，会被忽略。
        k: RRF 平滑常数，见 :data:`DEFAULT_RRF_K`。
        top_k: 融合后截断的条数；``None`` 表示全留。

    Returns:
        list[dict]: 每条含原始字段，外加三个融合字段：
            - ``score``：原始 RRF 分（同一块被多路召回会累加）；
            - ``similarity``：归一化到 (0, 1] 的相关度，三路都排第 1 时为 1.0，
              方便前端展示、也方便沿用原来的阈值过滤口径；
            - ``routes``：命中该块的路名列表，排障与「多路召回」演示都用得上。

    Notes:
        排序是确定性的：先按 ``score`` 降序；同分时按 ``dense_similarity``
        （语义路的余弦相似度，没有就按 0）降序；仍相同则按 ``chunk_id``
        字典序。这样同一问题连查两次，结果顺序不会抖动。
    """
    if k < 1:
        raise ValueError(f"RRF 平滑常数 k 必须 ≥ 1，收到 {k}")

    # 只统计「真的有命中」的路：某一路为空（例如 BM25 一个词都没匹配上）
    # 不该稀释别的路的归一化分母
    active_routes = [name for name, hits in route_hits.items() if hits]
    if not active_routes:
        return []

    fused: dict[str, dict[str, Any]] = {}
    for name in active_routes:
        # enumerate 从 1 开始：rank 指的是「第几名」，不是下标
        for rank, hit in enumerate(route_hits[name], start=1):
            chunk_id = hit["chunk_id"]
            entry = fused.get(chunk_id)
            if entry is None:
                # 第一次见到这个块：把该路的字段当作底稿（同块在不同路里的
                # 正文/出处完全一致，取谁都一样）
                entry = {**hit, "score": 0.0, "routes": []}
                fused[chunk_id] = entry
            elif not entry.get("dense_similarity"):
                # 先被 BM25 捞到、后来才被语义路捞到：补上余弦相似度，
                # 便于同分排序时偏向语义更近的块
                entry["dense_similarity"] = hit.get("dense_similarity")
            entry["score"] += 1.0 / (k + rank)
            entry["routes"].append(name)

    # 归一化分母：假如某一块的每一路都排第 1，它能拿到的最高分。
    # 用它当分母，similarity 就落回 (0, 1]，且与「用了几路」无关——
    # 三路全开时三路第一是 1.0，只有一路开时该路第一同样是 1.0
    ceiling = len(active_routes) / (k + 1)

    results: list[dict[str, Any]] = []
    for entry in fused.values():
        entry["score"] = round(entry["score"], 8)
        entry["similarity"] = round(min(1.0, entry["score"] / ceiling), 4)
        results.append(entry)

    results.sort(
        key=lambda item: (
            -item["score"],
            -float(item.get("dense_similarity") or 0.0),
            item["chunk_id"],
        )
    )
    return results[:top_k] if top_k is not None else results
