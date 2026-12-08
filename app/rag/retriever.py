"""统一检索层（第七阶段 7.1）。

原项目里有**三套**各写各的检索逻辑：

1. `app/rag/love_rag.py` —— 只负责建索引 + 拿 store，本身不检索；
2. `app/rag/love_eval.py` —— 自己实现了一个 `StatusThresholdRetriever`（带阈值 + status 过滤），
   还有 5 套 `RagEvalProfile` 消融配置；
3. `app/tools/RAGSearchTool.py` —— **完全另一套**：`MultiQueryRetriever` + k=3，
   **没有阈值、没有去重、没有 status 过滤、没有引用格式**。

后果：
- 生产链路（`RAGSearchTool`）用的检索质量**低于**离线评测测的那套 —— 评测结论不可信；
- 改检索策略要改三处。

本模块把三者收敛成**一个检索入口** `UnifiedRetriever`：

    query
      -> 检索（当前仅 `rag_knowledge` 客服知识集合）
      -> 自适应相似度阈值（低于阈值 -> 无高分则放宽，避免"该答却拒答"）
      -> 去重（内容指纹）
      -> 引用格式化（带 source/section 的可引用文本）
      -> RetrievalResult

2026-12 改造说明
----------------
- 情感知识库（`love_knowledge` 集合 / `love_rag.py` / `love_eval.py` /
  `love_docs/`）**已整体移除**；
- 过滤维度由 `status`（单身/恋爱/已婚）改为 `category`
  （售后政策 / 产品说明 / 产品常见问题），语义更贴合客服场景；
- 仍保留"多集合"扩展能力：后续新增商品知识集合时只需在
  `COLLECTION_LABELS` 与 `_default_stores` 里登记即可。

**自适应阈值**：
- 先用严格阈值（默认 0.30 相似度）；
- 若一个都没命中，放宽到宽松阈值（默认 0.15）再试一次；
- 记录用了哪档，便于评测归因。

设计约束：复用现有 PGVector + DashScopeEmbedding，不引入新框架。
"""
from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Protocol

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 阈值常量
# ---------------------------------------------------------------------------

# 严格档：相似度 >= 该值才算命中（余弦距离 = 1 - 相似度）
STRICT_SIMILARITY_THRESHOLD = 0.30
# 宽松档：严格档没命中时放宽到该值（避免"应该能答却拒答"）
RELAXED_SIMILARITY_THRESHOLD = 0.15
# 绝对底线：低于该值即使放宽也不要（噪声）
ABSOLUTE_MIN_SIMILARITY = 0.05

# 集合名 -> 中文名（用于引用标注）
COLLECTION_LABELS: dict[str, str] = {
    "rag_knowledge": "客服知识库",
    "product_knowledge": "商品知识库",
}

# ---------------------------------------------------------------------------
# 向量库协议（便于离线测试注入假实现）
# ---------------------------------------------------------------------------

class VectorStoreLike(Protocol):
    """PGVector 的最小接口约定。"""

    def similarity_search_with_score(
        self,
        query: str,
        k: int = 5,
        filter: Any | None = None,
    ) -> list[tuple[Any, float]]:
        """返回 [(Document, distance), ...]。"""
        ...


# ---------------------------------------------------------------------------
# 结果模型
# ---------------------------------------------------------------------------

@dataclass
class RetrievedDoc:
    """一条检索结果。"""

    content: str
    score: float                      # 相似度（0~1，1 最相似）
    collection: str = ""
    source: str = ""                  # 来源文件名
    section: int | None = None        # 文档小节序号
    category: str | None = None       # 知识分类（售后政策/产品说明/产品常见问题）
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def fingerprint(self) -> str:
        """内容指纹（用于去重）。"""
        normalized = re.sub(r"\s+", "", self.content)
        return hashlib.md5(normalized.encode("utf-8")).hexdigest()

    @property
    def citation(self) -> str:
        """引用标注（Skill 要求"标注来源"）。"""
        parts = [COLLECTION_LABELS.get(self.collection, self.collection or "知识库")]
        if self.source:
            parts.append(self.source)
        if self.section:
            parts.append(f"第{self.section}节")
        return " / ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": round(self.score, 4),
            "collection": self.collection,
            "source": self.source,
            "section": self.section,
            "category": self.category,
            "citation": self.citation,
            "chars": len(self.content),
            "preview": self.content[:120],
        }


@dataclass
class RetrievalResult:
    """一次检索的完整结果。"""

    docs: list[RetrievedDoc] = field(default_factory=list)
    threshold_used: float = STRICT_SIMILARITY_THRESHOLD
    relaxed: bool = False             # 是否走了宽松档
    query: str = ""
    collections: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def is_empty(self) -> bool:
        return not self.docs

    @property
    def top_score(self) -> float:
        return self.docs[0].score if self.docs else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "count": len(self.docs),
            "threshold_used": round(self.threshold_used, 4),
            "relaxed": self.relaxed,
            "collections": self.collections,
            "error": self.error,
            "docs": [d.to_dict() for d in self.docs],
        }


# ---------------------------------------------------------------------------
# 检索器
# ---------------------------------------------------------------------------

class UnifiedRetriever:
    """统一检索器。"""

    def __init__(
        self,
        stores: dict[str, VectorStoreLike] | None = None,
        *,
        top_k: int = 3,
        strict_threshold: float = STRICT_SIMILARITY_THRESHOLD,
        relaxed_threshold: float = RELAXED_SIMILARITY_THRESHOLD,
        absolute_min: float = ABSOLUTE_MIN_SIMILARITY,
        category_filter: str | None = None,
        deduplicate: bool = True,
        include_citations: bool = True,
    ) -> None:
        """
        参数
            stores: 集合名 -> 向量库。None 表示懒加载默认集合。
            top_k: 每个集合取多少条（去重后总量可能更多）
            strict_threshold: 严格档相似度阈值
            relaxed_threshold: 宽松档相似度阈值
            category_filter: 按知识分类过滤（售后政策/产品说明/产品常见问题），None 不过滤
            deduplicate: 是否去重
            include_citations: 是否在格式化输出里带引用标注
        """
        self._stores = stores
        self.top_k = top_k
        self.strict_threshold = strict_threshold
        self.relaxed_threshold = relaxed_threshold
        self.absolute_min = absolute_min
        self.category_filter = category_filter
        self.deduplicate = deduplicate
        self.include_citations = include_citations

    # -- 集合装载 -----------------------------------------------------------
    def _default_stores(self) -> dict[str, VectorStoreLike]:
        """默认集合：接客服知识集合 + 商品知识集合。

        阶段 8：商品说明文档拆成了独立的 `product_knowledge` 集合，
        这里**两个集合都接上** —— 检索层本来就是多集合设计，
        现在是第一次真正用起来。

        为什么要同时接两个
        ------------------
        因为**用户的问题不落在集合边界上**：
        "星云 Pro 多少钱" -> 商品集合（商品价格）
        "专业版多少钱"   -> 客服集合（套餐资费）
        "耳机买完能退吗" -> 客服集合（退换货政策）

        集合隔离解决的是"**索引时不该混**"（商品集合里没有政策文档），
        检索时**多集合召回**解决的是"**问题可能落在任一集合**"。
        两件事不矛盾 —— 索引端隔离保证精度，检索端并行保证召回。

        某个集合加载失败不影响其它集合 —— 单个集合挂掉不该让整个检索瘫掉。
        """
        stores: dict[str, VectorStoreLike] = {}
        try:
            from app.rag.vector_store import get_vector_store

            stores["rag_knowledge"] = get_vector_store()
        except Exception:
            logger.exception("load rag_knowledge store failed")
        try:
            from app.rag.vector_store import get_product_vector_store

            stores["product_knowledge"] = get_product_vector_store()
        except Exception:
            logger.exception("load product_knowledge store failed")
        return stores

    def stores(self) -> dict[str, VectorStoreLike]:
        if self._stores is None:
            self._stores = self._default_stores()
        return self._stores

    def collections(self) -> list[str]:
        """当前接了哪些集合。"""
        return list(self.stores().keys())

    # -- 检索 ---------------------------------------------------------------
    def retrieve(
        self,
        query: str,
        *,
        top_k: int | None = None,
        category_filter: str | None = ...,   # type: ignore[assignment]
        strict_threshold: float | None = None,
    ) -> RetrievalResult:
        """检索。

        流程：多集合检索 -> 阈值（自适应）-> 去重 -> 排序。
        """
        k = top_k or self.top_k
        category = self.category_filter if category_filter is ... else category_filter
        strict = self.strict_threshold if strict_threshold is None else strict_threshold

        result = RetrievalResult(query=query)
        if not query or not query.strip():
            return result

        stores = self.stores()
        if not stores:
            result.error = "没有可用的向量库"
            return result

        result.collections = list(stores.keys())

        # ① 全集合召回（每个集合取 k 条）
        candidates: list[RetrievedDoc] = []
        for collection, store in stores.items():
            try:
                candidates.extend(self._search_one(store, collection, query, k, category))
            except Exception as exc:
                logger.warning("rag search failed collection=%s: %s", collection, exc)
                result.error = f"{collection}: {exc}"

        if not candidates:
            return result

        # ② 自适应阈值
        accepted = [d for d in candidates if d.score >= strict]
        threshold_used = strict
        relaxed = False
        if not accepted:
            # 严格档没命中 -> 放宽（避免"应该能答却拒答"）
            relaxed_candidates = [d for d in candidates if d.score >= self.relaxed_threshold]
            if relaxed_candidates:
                accepted = relaxed_candidates
                threshold_used = self.relaxed_threshold
                relaxed = True
            else:
                # 宽松档也没有 -> 只保留不低于绝对底线的（宁可少也不要噪声）
                accepted = [d for d in candidates if d.score >= self.absolute_min]
                threshold_used = self.absolute_min
                relaxed = True

        result.threshold_used = threshold_used
        result.relaxed = relaxed

        # ③ 去重 + 排序
        if self.deduplicate:
            accepted = self._deduplicate(accepted)
        accepted.sort(key=lambda d: d.score, reverse=True)
        result.docs = accepted

        logger.info(
            "rag retrieve q=%r candidates=%d accepted=%d threshold=%.2f relaxed=%s",
            query[:40], len(candidates), len(accepted), threshold_used, relaxed,
        )
        return result

    def _search_one(
        self,
        store: VectorStoreLike,
        collection: str,
        query: str,
        k: int,
        category: str | None,
    ) -> list[RetrievedDoc]:
        """在单个集合里检索。"""
        filter_dict = {"category": category} if category else None
        raw = store.similarity_search_with_score(query, k=k, filter=filter_dict)

        docs: list[RetrievedDoc] = []
        for item in raw:
            document, distance = item
            # PGVector 用余弦距离：distance = 1 - similarity
            score = 1.0 - float(distance)
            metadata = dict(getattr(document, "metadata", {}) or {})
            docs.append(RetrievedDoc(
                content=getattr(document, "page_content", "") or "",
                score=score,
                collection=collection,
                source=str(metadata.get("source", "") or ""),
                section=metadata.get("section"),
                category=metadata.get("category"),
                metadata=metadata,
            ))
        return docs

    @staticmethod
    def _deduplicate(docs: list[RetrievedDoc]) -> list[RetrievedDoc]:
        """按内容指纹去重（保留分数最高的）。"""
        seen: set[str] = set()
        unique: list[RetrievedDoc] = []
        for doc in sorted(docs, key=lambda d: d.score, reverse=True):
            fingerprint = doc.fingerprint
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            unique.append(doc)
        return unique

    # -- 格式化 -------------------------------------------------------------
    def format(self, result: RetrievalResult, *, max_chars: int = 3000) -> str:
        """把结果格式化成给模型看的文本（带引用标注）。"""
        if result.is_empty:
            return ""

        blocks: list[str] = []
        used = 0
        for index, doc in enumerate(result.docs, start=1):
            content = doc.content.strip()
            if not content:
                continue
            header = f"[{index}] 来源：{doc.citation}"
            block = f"{header}\n{content}"
            if used + len(block) > max_chars:
                remaining = max_chars - used
                if remaining > 100:
                    blocks.append(block[:remaining])
                break
            blocks.append(block)
            used += len(block)

        if not blocks:
            return ""
        return "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# 全局实例
# ---------------------------------------------------------------------------

_retriever: UnifiedRetriever | None = None


def get_retriever() -> UnifiedRetriever:
    """获取全局统一检索器。"""
    global _retriever
    if _retriever is None:
        _retriever = UnifiedRetriever()
    return _retriever
