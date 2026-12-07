"""RAG 编排层测试（阶段 3.4）。

覆盖：查询规划、查询改写、重排、四段式结构化、整条流水线。
用假检索器，不依赖真实向量库。
"""
import pytest

from app.rag.orchestrator import (
    CATEGORY_AFTER_SALES,
    CATEGORY_FAQ,
    CATEGORY_PRODUCT,
    QueryPlanner,
    QueryRewriter,
    RagOrchestrator,
    RerankContext,
    Reranker,
)
from app.rag.retriever import RetrievedDoc, RetrievalResult, UnifiedRetriever


def make_doc(content, score=0.5, category=None, source="doc.md", section=None):
    return RetrievedDoc(
        content=content,
        score=score,
        collection="rag_knowledge",
        source=source,
        section=section,
        category=category,
    )


class FakeDoc:
    """模拟 langchain Document（UnifiedRetriever 读 page_content / metadata）。"""

    def __init__(self, content, metadata=None):
        self.page_content = content
        self.metadata = metadata or {}


class FakeStore:
    """假向量库。

    返回 langchain 风格的 Document —— `UnifiedRetriever._search_one`
    读的是 `document.page_content` 和 `document.metadata`。
    """

    def __init__(self, docs_by_query=None, default=None):
        self.docs_by_query = docs_by_query or {}
        self.default = default or []
        self.calls = []

    def similarity_search_with_score(self, query, k=5, filter=None):
        self.calls.append({"query": query, "k": k, "filter": filter})
        docs = self.docs_by_query.get(query, self.default)
        # 按 filter 过滤（模拟 PGVector 端过滤）
        if filter:
            wanted = filter.get("category")
            docs = [d for d in docs if d.category in (None, wanted)]
        out = []
        for doc in docs[:k]:
            metadata = {
                "source": doc.source,
                "section": doc.section,
                "category": doc.category,
            }
            out.append((FakeDoc(doc.content, metadata), 1.0 - doc.score))
        return out


def make_retriever(store):
    return UnifiedRetriever(stores={"rag_knowledge": store}, top_k=5)


# ---------------------------------------------------------------------------
# 查询规划
# ---------------------------------------------------------------------------
class TestQueryPlanner:
    def setup_method(self):
        self.planner = QueryPlanner()

    def test_greeting_skips_retrieval(self):
        plan = self.planner.plan("你好")
        assert not plan.should_retrieve

    def test_real_question_retrieves(self):
        plan = self.planner.plan("退款政策是什么")
        assert plan.should_retrieve

    def test_detects_after_sales_category(self):
        plan = self.planner.plan("退款政策是什么")
        assert plan.target_category == CATEGORY_AFTER_SALES

    def test_detects_product_category(self):
        plan = self.planner.plan("产品参数和规格说明")
        assert plan.target_category == CATEGORY_PRODUCT

    def test_ambiguous_has_no_category(self):
        """平手时不分类 —— 错误过滤比不过滤更糟。"""
        plan = self.planner.plan("怎么用")
        assert plan.target_category in (None, CATEGORY_FAQ)

    def test_splits_multi_intent_query(self):
        plan = self.planner.plan("退款政策是什么，运费谁承担")
        assert len(plan.sub_queries) >= 2

    def test_short_fragment_not_split(self):
        plan = self.planner.plan("退款，怎么退")
        assert plan.sub_queries == ["退款，怎么退"]

    def test_empty_query(self):
        plan = self.planner.plan("")
        assert not plan.should_retrieve


# ---------------------------------------------------------------------------
# 查询改写
# ---------------------------------------------------------------------------
class TestQueryRewriter:
    def setup_method(self):
        self.rewriter = QueryRewriter()

    def test_original_is_first(self):
        variants = self.rewriter.rewrite("退款")
        assert variants[0] == "退款"

    def test_colloquial_to_formal(self):
        variants = self.rewriter.rewrite("退钱")
        assert "退款" in variants

    def test_no_double_replacement(self):
        """"退钱" -> "退款"，不能变成 "退款钱"。"""
        variants = self.rewriter.rewrite("退钱")
        assert "退款钱" not in variants

    def test_password_synonyms(self):
        variants = self.rewriter.rewrite("忘了密码")
        assert "找回密码" in variants

    def test_price_synonyms(self):
        variants = self.rewriter.rewrite("多少钱")
        assert "价格" in variants

    def test_empty_query(self):
        assert self.rewriter.rewrite("") == []


# ---------------------------------------------------------------------------
# 重排
# ---------------------------------------------------------------------------
class TestReranker:
    def setup_method(self):
        self.reranker = Reranker()

    def test_category_match_bonus(self):
        """分类匹配的文档排前面，即使原始相似度略低。"""
        docs = [
            make_doc("常见问题解答", score=0.50, category=CATEGORY_FAQ),
            make_doc("退款政策条款", score=0.45, category=CATEGORY_AFTER_SALES),
        ]
        ranked = self.reranker.rerank(
            docs, RerankContext(query="退款", target_category=CATEGORY_AFTER_SALES)
        )
        assert ranked[0].category == CATEGORY_AFTER_SALES

    def test_keyword_coverage_bonus(self):
        docs = [
            make_doc("泛泛的说明", score=0.50),
            make_doc("退款政策：购买后 7 天内可全额退款", score=0.48),
        ]
        ranked = self.reranker.rerank(docs, RerankContext(query="退款政策"))
        assert "退款" in ranked[0].content
    def test_limit_per_source(self):
        docs = [
            make_doc("同源1", source="a.md"),
            make_doc("同源2", source="a.md"),
            make_doc("同源3", source="a.md"),
            make_doc("异源", source="b.md"),
        ]
        limited = self.reranker.limit_per_source(docs, max_per_source=2)
        assert len(limited) == 3
        assert sum(1 for d in limited if d.source == "a.md") == 2


# ---------------------------------------------------------------------------
# 四段式
# ---------------------------------------------------------------------------
class TestFourSection:
    def test_template_has_four_sections(self):
        from app.rag.orchestrator import FOUR_SECTION_TEMPLATE

        for marker in ("直接回答", "依据", "补充说明", "后续建议"):
            assert marker in FOUR_SECTION_TEMPLATE

    def test_template_warns_against_fabrication(self):
        from app.rag.orchestrator import FOUR_SECTION_TEMPLATE

        assert "拼凑" in FOUR_SECTION_TEMPLATE


# ---------------------------------------------------------------------------
# 流水线
# ---------------------------------------------------------------------------
class TestOrchestrator:
    def test_end_to_end(self):
        store = FakeStore(default=[
            make_doc("退款政策：购买后 7 天内未使用付费功能可全额退款",
                     score=0.8, category=CATEGORY_AFTER_SALES),
        ])
        orchestrator = RagOrchestrator(retriever=make_retriever(store))
        result = orchestrator.orchestrate("退款政策")

        assert result.docs
        assert result.structured is not None
        assert result.structured.has_evidence
        assert result.structured.evidence
        assert result.plan.should_retrieve

    def test_greeting_returns_empty(self):
        store = FakeStore(default=[make_doc("x", score=0.9)])
        orchestrator = RagOrchestrator(retriever=make_retriever(store))
        result = orchestrator.orchestrate("你好")
        assert result.docs == []
        assert not result.structured.has_evidence

    def test_no_results_reports_missing(self):
        store = FakeStore(default=[])
        orchestrator = RagOrchestrator(retriever=make_retriever(store))
        result = orchestrator.orchestrate("退款政策")
        assert not result.docs
        formatted = orchestrator.format(result)
        assert "未检索到" in formatted
        assert "不要编造" in formatted

    def test_multi_query_used(self):
        store = FakeStore(default=[make_doc("内容", score=0.7)])
        orchestrator = RagOrchestrator(retriever=make_retriever(store))
        orchestrator.orchestrate("退款政策")
        assert len(store.calls) > 1

    def test_timings_recorded(self):
        store = FakeStore(default=[make_doc("内容", score=0.7)])
        orchestrator = RagOrchestrator(retriever=make_retriever(store))
        result = orchestrator.orchestrate("退款政策")
        assert "plan" in result.timings
        assert "retrieve" in result.timings
        assert "rerank" in result.timings

    def test_format_includes_citation(self):
        store = FakeStore(default=[
            make_doc("退款政策内容", score=0.8, category=CATEGORY_AFTER_SALES,
                     source="return_policy.md", section=2),
        ])
        orchestrator = RagOrchestrator(retriever=make_retriever(store))
        result = orchestrator.orchestrate("退款政策")
        formatted = orchestrator.format(result)
        assert "return_policy.md" in formatted
        assert "售后政策" in formatted

    def test_category_filter_applied(self):
        store = FakeStore(default=[
            make_doc("售后内容", score=0.8, category=CATEGORY_AFTER_SALES),
        ])
        orchestrator = RagOrchestrator(retriever=make_retriever(store))
        orchestrator.orchestrate("退款政策")
        # 规划器识别为售后政策 -> 检索时带 category 过滤
        # （UnifiedRetriever 把 category 转成 {"category": ...} 传给向量库）
        assert any(
            call["filter"] == {"category": CATEGORY_AFTER_SALES}
            for call in store.calls
        )

    def test_retrieval_failure_degrades(self):
        class BrokenStore:
            def similarity_search_with_score(self, query, k=5, filter=None):
                raise RuntimeError("向量库挂了")

        orchestrator = RagOrchestrator(retriever=make_retriever(BrokenStore()))
        result = orchestrator.orchestrate("退款政策")
        assert result.docs == []

    def test_top_k_respected(self):
        store = FakeStore(default=[
            make_doc(f"文档{i}", score=0.9 - i * 0.01, source=f"d{i}.md")
            for i in range(10)
        ])
        orchestrator = RagOrchestrator(retriever=make_retriever(store))
        result = orchestrator.orchestrate("退款政策", top_k=3)
        assert len(result.docs) <= 3
