"""客服知识库检索层离线评测的离线测试（假向量库，零真实调用）。

2026-12 改造：原 `love_eval`（情感知识库评测）随情感业务移除，
本文件改为 `app.rag.customer_eval` 的等价测试。
"""
from __future__ import annotations

import json
from pathlib import Path

from langchain_core.documents import Document

from app.rag.customer_eval import (
    CustomerEvalCase,
    ProfileMetrics,
    RagEvalProfile,
    build_report,
    build_retriever,
    evaluate_case,
    evaluate_profile,
    is_relevant,
    load_dataset,
)
from app.rag.retriever import UnifiedRetriever

DATASET_PATH = Path(__file__).resolve().parents[1] / "app" / "rag" / "customer_eval_dataset.json"


class FakeStore:
    """按固定相似度返回结果的假向量库。"""

    def __init__(self, docs):
        self._docs = docs

    def similarity_search_with_score(self, query, k=5, filter=None):
        out = []
        for content, similarity, metadata in self._docs:
            if filter and any(metadata.get(key) != value for key, value in filter.items()):
                continue
            out.append((Document(page_content=content, metadata=metadata), 1.0 - similarity))
        out.sort(key=lambda item: item[1])
        return out[:k]


# ---------------------------------------------------------------------------
# 数据集
# ---------------------------------------------------------------------------

def test_dataset_loads():
    cases = load_dataset()
    assert len(cases) >= 30, "任务书要求 30~50 条"
    assert len(cases) <= 50
    assert all(isinstance(c, CustomerEvalCase) for c in cases)


def test_dataset_ids_unique():
    cases = load_dataset()
    ids = [c.case_id for c in cases]
    assert len(ids) == len(set(ids))


def test_dataset_covers_all_topics():
    cases = load_dataset()
    topics = {c.topic for c in cases}
    expected = {"A-语义模糊", "B-多关键词", "C-短query", "D-HardNegative", "E-口语噪声"}
    assert expected.issubset(topics)


def test_dataset_covers_all_categories():
    cases = load_dataset()
    categories = {c.category for c in cases}
    assert categories == {"售后政策", "产品说明", "产品常见问题"}


def test_dataset_each_topic_has_enough_cases():
    cases = load_dataset()
    counts: dict[str, int] = {}
    for case in cases:
        counts[case.topic] = counts.get(case.topic, 0) + 1
    for topic, count in counts.items():
        assert count >= 5, f"{topic} 只有 {count} 条，区分度不足"


def test_dataset_gold_keywords_non_empty():
    cases = load_dataset()
    for case in cases:
        assert case.gold_keywords, f"{case.case_id} 没有 goldKeywords"
        assert case.min_keyword_matches >= 1
        assert case.min_keyword_matches <= len(case.gold_keywords)


def test_dataset_json_is_valid():
    data = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, list)
    for item in data:
        assert {"id", "question", "category", "topic", "goldKeywords", "minKeywordMatches"} <= set(item)


def test_dataset_questions_non_empty():
    for case in load_dataset():
        assert case.question.strip()
        assert len(case.question) >= 3


# ---------------------------------------------------------------------------
# 命中判定
# ---------------------------------------------------------------------------

def _doc(content, category="售后政策"):
    from app.rag.retriever import RetrievedDoc

    return RetrievedDoc(content=content, score=0.9, category=category)


def test_is_relevant_checks_category_and_keywords():
    case = CustomerEvalCase("X-01", "q", "售后政策", "t", ("七天", "全额退款"), 2)
    assert is_relevant(_doc("七天 可全额退款"), case)
    # category 不对
    assert not is_relevant(_doc("七天 可全额退款", category="产品说明"), case)
    # keyword 不够
    assert not is_relevant(_doc("七天"), case)


# ---------------------------------------------------------------------------
# 评测链路
# ---------------------------------------------------------------------------

def test_evaluate_case_hit():
    case = CustomerEvalCase("X-01", "怎么退款", "售后政策", "t", ("退款",), 1)
    store = FakeStore([("退款流程很重要", 0.9, {"category": "售后政策", "source": "a.md"})])
    retriever = UnifiedRetriever(stores={"rag_knowledge": store}, strict_threshold=0.3)
    result = evaluate_case(RagEvalProfile.FULL, case, retriever)
    assert result.hit_at_k
    assert result.reciprocal_rank == 1.0
    assert result.category_match_at_1


def test_evaluate_case_miss():
    case = CustomerEvalCase("X-01", "怎么退款", "售后政策", "t", ("完全不同的关键词",), 1)
    store = FakeStore([("退款流程很重要", 0.9, {"category": "售后政策"})])
    retriever = UnifiedRetriever(stores={"rag_knowledge": store}, strict_threshold=0.3)
    result = evaluate_case(RagEvalProfile.FULL, case, retriever)
    assert not result.hit_at_k
    assert result.reciprocal_rank == 0.0


def test_category_filter_profile():
    """Baseline-2 带 category 过滤，Baseline-0 不带。"""
    case = CustomerEvalCase("X-01", "q", "产品说明", "t", ("关键词",), 1)
    store = FakeStore([
        ("关键词但分类不对", 0.95, {"category": "售后政策"}),
        ("关键词且分类正确", 0.80, {"category": "产品说明"}),
    ])
    retriever = UnifiedRetriever(stores={"rag_knowledge": store}, strict_threshold=0.3)

    result = evaluate_case(RagEvalProfile.WITH_CATEGORY_FILTER, case, retriever)
    assert result.category_match_at_1, "带 category 过滤时 Top1 应为正确分类"

    result_no_filter = evaluate_case(RagEvalProfile.BASELINE_RAW, case, retriever)
    assert not result_no_filter.category_match_at_1, "不带过滤时高分错误分类会排在前面"


def test_build_retriever_per_profile():
    for profile in RagEvalProfile:
        retriever = build_retriever(profile)
        assert isinstance(retriever, UnifiedRetriever)
        assert retriever.deduplicate == profile.deduplicate


def test_evaluate_profile_metrics():
    case = CustomerEvalCase("X-01", "q", "售后政策", "t", ("关键词",), 1)
    store = FakeStore([("关键词内容", 0.9, {"category": "售后政策"})])
    retriever = UnifiedRetriever(stores={"rag_knowledge": store}, strict_threshold=0.3)
    metrics = evaluate_profile(RagEvalProfile.FULL, [case], retriever)
    assert isinstance(metrics, ProfileMetrics)
    assert metrics.total == 1
    assert metrics.hit_at_k == 1.0
    assert metrics.mrr_at_k == 1.0


def test_build_report_contains_metrics():
    case = CustomerEvalCase("X-01", "q", "售后政策", "t", ("关键词",), 1)
    store = FakeStore([("关键词内容", 0.9, {"category": "售后政策"})])
    metrics = []
    for profile in RagEvalProfile:
        retriever = build_retriever(profile)
        metrics.append(evaluate_profile(profile, [case], retriever))
    report = build_report(metrics, 1)
    assert "Hit@5" in report
    assert "MRR@5" in report
    assert "CategoryAcc@1" in report
    assert "Baseline-0" in report
