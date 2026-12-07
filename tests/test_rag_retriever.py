"""第七阶段测试：统一检索层（阈值/去重/引用）+ 多集合。

用假向量库（FakeVectorStore）离线测试，**零真实模型调用、零数据库依赖**。

2026-12 改造：情感知识库（love_knowledge / status 过滤）移除，
改为客服知识库（rag_knowledge / category 过滤）。
"""
from __future__ import annotations

import pytest
from langchain_core.documents import Document

from app.rag.retriever import (
    ABSOLUTE_MIN_SIMILARITY,
    RELAXED_SIMILARITY_THRESHOLD,
    STRICT_SIMILARITY_THRESHOLD,
    RetrievedDoc,
    RetrievalResult,
    UnifiedRetriever,
)
from app.tools.RAGSearchTool import RAGSearchTool


# ---------------------------------------------------------------------------
# 假向量库
# ---------------------------------------------------------------------------

class FakeVectorStore:
    """按关键词匹配返回固定结果的假向量库。

    similarity_search_with_score 返回 [(Document, distance)]，
    distance = 1 - similarity（与 PGVector 余弦距离语义一致）。
    """

    def __init__(self, docs: list[tuple[Document, float]]):
        self._docs = docs
        self.calls: list[dict] = []

    def similarity_search_with_score(self, query, k=5, filter=None):
        self.calls.append({"query": query, "k": k, "filter": filter})
        results = []
        for document, similarity in self._docs:
            if filter:
                matched = all(document.metadata.get(key) == value for key, value in filter.items())
                if not matched:
                    continue
            results.append((document, 1.0 - similarity))
        results.sort(key=lambda item: item[1])
        return results[:k]


def make_doc(content: str, similarity: float, **metadata) -> tuple[Document, float]:
    return Document(page_content=content, metadata=metadata), similarity


def customer_store() -> FakeVectorStore:
    return FakeVectorStore([
        make_doc("#### 退换货政策\n购买后 7 天内未使用付费功能，可全额退款。", 0.85,
                 category="售后政策", source="return_policy.md", section=1),
        make_doc("#### 退款到账时间\n银行卡退款审核通过后 3-7 个工作日到账。", 0.62,
                 category="售后政策", source="return_policy.md", section=4),
        make_doc("#### 账号安全\n忘记密码可通过绑定手机号重置密码。", 0.40,
                 category="产品说明", source="account_security.md", section=1),
    ])


def product_store() -> FakeVectorStore:
    return FakeVectorStore([
        make_doc("#### 会员价格方案\n标准版 99 元/月，含无限次咨询。", 0.78,
                 category="产品说明", source="pricing_plan.md", section=2),
        make_doc("#### 常见问题\n接口调用返回 401 未授权时先检查密钥。", 0.35,
                 category="产品常见问题", source="technical_support.md", section=5),
    ])


# ---------------------------------------------------------------------------
# 阈值
# ---------------------------------------------------------------------------

def test_retrieve_applies_strict_threshold():
    retriever = UnifiedRetriever(
        stores={"rag_knowledge": customer_store()},
        strict_threshold=0.5,
        relaxed_threshold=0.15,
        absolute_min=0.05,
    )
    result = retriever.retrieve("退款政策")
    # 0.85 / 0.62 命中；0.40 不命中
    assert len(result.docs) == 2
    assert result.threshold_used == 0.5
    assert result.relaxed is False


def test_retrieve_relaxes_when_strict_fails():
    """严格档没命中 -> 自动放宽（避免"应该能答却拒答"）。"""
    store = FakeVectorStore([make_doc("勉强相关的内容", 0.20)])
    retriever = UnifiedRetriever(
        stores={"rag_knowledge": store},
        strict_threshold=0.30,
        relaxed_threshold=0.15,
        absolute_min=0.05,
    )
    result = retriever.retrieve("问题")
    assert len(result.docs) == 1
    assert result.relaxed is True
    assert result.threshold_used == RELAXED_SIMILARITY_THRESHOLD


def test_retrieve_drops_noise_below_absolute_min():
    """连宽松档都没有 -> 只保留不低于绝对底线的。"""
    store = FakeVectorStore([make_doc("完全无关的噪声", 0.01)])
    retriever = UnifiedRetriever(
        stores={"rag_knowledge": store},
        strict_threshold=0.30,
        relaxed_threshold=0.15,
        absolute_min=0.05,
    )
    result = retriever.retrieve("问题")
    assert result.docs == []


def test_retrieve_empty_query():
    retriever = UnifiedRetriever(stores={"rag_knowledge": customer_store()})
    result = retriever.retrieve("")
    assert result.is_empty
    assert result.docs == []


def test_retrieve_no_stores_returns_error():
    retriever = UnifiedRetriever(stores={})
    result = retriever.retrieve("问题")
    assert result.is_empty
    assert result.error


# ---------------------------------------------------------------------------
# 多集合
# ---------------------------------------------------------------------------

def test_retrieve_from_both_collections():
    """两个集合都接（多集合检索能力保留）。"""
    retriever = UnifiedRetriever(
        stores={"rag_knowledge": customer_store(), "product_knowledge": product_store()},
        strict_threshold=0.3,
    )
    result = retriever.retrieve("退款政策 / 价格")
    assert set(result.collections) == {"rag_knowledge", "product_knowledge"}
    assert len(result.docs) >= 3


def test_collection_failure_does_not_break_others():
    """一个集合挂掉，另一个照常返回。"""
    class BrokenStore:
        def similarity_search_with_score(self, query, k=5, filter=None):
            raise RuntimeError("PG 连接失败")

    retriever = UnifiedRetriever(
        stores={"rag_knowledge": BrokenStore(), "product_knowledge": product_store()},
        strict_threshold=0.3,
    )
    result = retriever.retrieve("价格")
    assert len(result.docs) >= 1
    assert result.error is not None


# ---------------------------------------------------------------------------
# 去重
# ---------------------------------------------------------------------------

def test_deduplicate_removes_identical_content():
    same = "#### 退款政策\n购买后 7 天内未使用可全额退款。"
    store = FakeVectorStore([
        make_doc(same, 0.85, source="a.md", section=1),
        make_doc(same, 0.80, source="b.md", section=2),
    ])
    retriever = UnifiedRetriever(stores={"rag_knowledge": store}, strict_threshold=0.3)
    result = retriever.retrieve("退款")
    assert len(result.docs) == 1
    assert result.docs[0].score == pytest.approx(0.85)


def test_deduplicate_across_collections():
    """跨集合去重（同一内容出现在两个集合里也只留一条）。"""
    same = "完全一样的内容"
    store_a = FakeVectorStore([make_doc(same, 0.9, source="a.md")])
    store_b = FakeVectorStore([make_doc(same, 0.7, source="b.md")])
    retriever = UnifiedRetriever(
        stores={"rag_knowledge": store_a, "product_knowledge": store_b},
        strict_threshold=0.3,
    )
    result = retriever.retrieve("问题")
    assert len(result.docs) == 1


def test_deduplicate_disabled():
    same = "完全一样的内容"
    store = FakeVectorStore([
        make_doc(same, 0.9, source="a.md"),
        make_doc(same, 0.7, source="b.md"),
    ])
    retriever = UnifiedRetriever(
        stores={"rag_knowledge": store}, strict_threshold=0.3, deduplicate=False
    )
    result = retriever.retrieve("问题")
    assert len(result.docs) == 2


def test_deduplicate_ignores_whitespace_differences():
    store = FakeVectorStore([
        make_doc("内容   有   空格", 0.9, source="a.md"),
        make_doc("内容 有 空格", 0.8, source="b.md"),
    ])
    retriever = UnifiedRetriever(stores={"rag_knowledge": store}, strict_threshold=0.3)
    result = retriever.retrieve("问题")
    assert len(result.docs) == 1


# ---------------------------------------------------------------------------
# category 过滤
# ---------------------------------------------------------------------------

def test_category_filter_passed_to_store():
    """category 过滤下推到向量库（PG 端 JSONB 过滤）。"""
    store = customer_store()
    retriever = UnifiedRetriever(
        stores={"rag_knowledge": store}, category_filter="售后政策", strict_threshold=0.3
    )
    retriever.retrieve("退款")
    assert store.calls[0]["filter"] == {"category": "售后政策"}


def test_category_filter_override_per_call():
    store = customer_store()
    retriever = UnifiedRetriever(stores={"rag_knowledge": store}, strict_threshold=0.3)
    retriever.retrieve("退款", category_filter="产品说明")
    assert store.calls[0]["filter"] == {"category": "产品说明"}


def test_category_filter_none_means_no_filter():
    store = customer_store()
    retriever = UnifiedRetriever(stores={"rag_knowledge": store}, strict_threshold=0.3)
    retriever.retrieve("退款")
    assert store.calls[0]["filter"] is None


# ---------------------------------------------------------------------------
# 引用格式
# ---------------------------------------------------------------------------

def test_citation_format():
    doc = RetrievedDoc(
        content="内容",
        score=0.9,
        collection="rag_knowledge",
        source="return_policy.md",
        section=3,
    )
    assert "客服知识库" in doc.citation
    assert "return_policy.md" in doc.citation
    assert "第3节" in doc.citation


def test_format_includes_citations():
    retriever = UnifiedRetriever(
        stores={"rag_knowledge": customer_store()}, strict_threshold=0.3, top_k=2
    )
    result = retriever.retrieve("退款")
    text = retriever.format(result)
    assert "来源：" in text
    assert "客服知识库" in text
    assert "[1]" in text


def test_format_respects_max_chars():
    retriever = UnifiedRetriever(
        stores={"rag_knowledge": customer_store()}, strict_threshold=0.3, top_k=5
    )
    result = retriever.retrieve("退款")
    text = retriever.format(result, max_chars=100)
    assert len(text) <= 120


def test_format_empty_result():
    retriever = UnifiedRetriever(stores={"rag_knowledge": customer_store()})
    result = RetrievalResult()
    assert retriever.format(result) == ""


def test_result_to_dict():
    retriever = UnifiedRetriever(stores={"rag_knowledge": customer_store()}, strict_threshold=0.3)
    data = retriever.retrieve("退款").to_dict()
    assert data["count"] >= 1
    assert data["docs"][0]["citation"]


def test_default_stores_only_loads_customer_collection():
    """默认集合只接客服知识集合，情感集合已移除。"""
    from app.rag.retriever import COLLECTION_LABELS

    assert "love_knowledge" not in COLLECTION_LABELS
    assert "rag_knowledge" in COLLECTION_LABELS


# ---------------------------------------------------------------------------
# RAGSearchTool 接入
# ---------------------------------------------------------------------------

def test_tool_returns_cited_content():
    tool = RAGSearchTool(retriever=UnifiedRetriever(
        stores={"rag_knowledge": customer_store()}, strict_threshold=0.3
    ))
    output = tool._run("退款政策是什么")
    assert "来源：" in output
    assert "退款" in output


def test_tool_says_not_found_when_empty():
    tool = RAGSearchTool(retriever=UnifiedRetriever(
        stores={"rag_knowledge": FakeVectorStore([make_doc("噪声", 0.01)])},
        strict_threshold=0.3,
    ))
    output = tool._run("完全无关的问题")
    assert "未检索到" in output
    assert "不要编造" in output or "通用建议" in output


def test_tool_reports_error():
    class BrokenStore:
        def similarity_search_with_score(self, query, k=5, filter=None):
            raise RuntimeError("PG 挂了")

    tool = RAGSearchTool(retriever=UnifiedRetriever(stores={"rag_knowledge": BrokenStore()}))
    output = tool._run("问题")
    assert "检索失败" in output


def test_tool_marks_relaxed_result():
    store = FakeVectorStore([make_doc("勉强相关", 0.20)])
    tool = RAGSearchTool(retriever=UnifiedRetriever(
        stores={"rag_knowledge": store}, strict_threshold=0.30, relaxed_threshold=0.15
    ))
    output = tool._run("问题")
    assert "阈值已放宽" in output


def test_tool_accepts_category_parameter():
    """status 参数已改为 category。"""
    store = customer_store()
    tool = RAGSearchTool(retriever=UnifiedRetriever(
        stores={"rag_knowledge": store}, strict_threshold=0.3
    ))
    tool._run("退款", category="售后政策")
    assert store.calls[0]["filter"] == {"category": "售后政策"}


@pytest.mark.asyncio
async def test_tool_arun_works():
    tool = RAGSearchTool(retriever=UnifiedRetriever(
        stores={"rag_knowledge": customer_store()}, strict_threshold=0.3
    ))
    output = await tool._arun("退款")
    assert "来源：" in output
