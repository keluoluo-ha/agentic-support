"""第七阶段：评测集与评测链路的离线测试（假向量库，零真实调用）。"""
from __future__ import annotations

import json
from pathlib import Path

from langchain_core.documents import Document

from app.rag.love_eval import (
    LoveEvalCase,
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

DATASET_PATH = Path(__file__).resolve().parents[1] / "app" / "rag" / "love_eval_dataset.json"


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
    assert all(isinstance(c, LoveEvalCase) for c in cases)


def test_dataset_ids_unique():
    cases = load_dataset()
    ids = [c.case_id for c in cases]
    assert len(ids) == len(set(ids))


def test_dataset_covers_all_topics():
    cases = load_dataset()
    topics = {c.topic for c in cases}
    expected = {"A-语义模糊", "B-多关键词", "C-短query", "D-HardNegative", "E-口语噪声"}
    assert expected.issubset(topics)


def test_dataset_covers_all_status():
    cases = load_dataset()
    statuses = {c.status for c in cases}
    assert statuses == {"单身", "恋爱", "已婚"}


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
        assert {"id", "question", "status", "topic", "goldKeywords", "minKeywordMatches"} <= set(item)


def test_dataset_questions_non_empty():
    for case in load_dataset():
        assert case.question.strip()
        assert len(case.question) >= 3


# ---------------------------------------------------------------------------
# 命中判定
# ---------------------------------------------------------------------------

def _doc(content, status="恋爱"):
    from app.rag.retriever import RetrievedDoc

    return RetrievedDoc(content=content, score=0.9, status=status)


def test_is_relevant_checks_status_and_keywords():
    case = LoveEvalCase("X-01", "q", "恋爱", "t", ("冷静情绪", "真诚倾听"), 2)
    assert is_relevant(_doc("冷静情绪 真诚倾听"), case)
    # status 不对
    assert not is_relevant(_doc("冷静情绪 真诚倾听", status="单身"), case)
    # keyword 不够
    assert not is_relevant(_doc("冷静情绪"), case)


# ---------------------------------------------------------------------------
# 评测链路
# ---------------------------------------------------------------------------

def test_evaluate_case_hit():
    case = LoveEvalCase("X-01", "怎么沟通", "恋爱", "t", ("冷静情绪",), 1)
    store = FakeStore([("冷静情绪很重要", 0.9, {"status": "恋爱", "source": "a.md"})])
    retriever = UnifiedRetriever(stores={"love_knowledge": store}, strict_threshold=0.3)
    result = evaluate_case(RagEvalProfile.FULL, case, retriever)
    assert result.hit_at_k
    assert result.reciprocal_rank == 1.0
    assert result.status_match_at_1


def test_evaluate_case_miss():
    case = LoveEvalCase("X-01", "怎么沟通", "恋爱", "t", ("完全不同的关键词",), 1)
    store = FakeStore([("冷静情绪很重要", 0.9, {"status": "恋爱"})])
    retriever = UnifiedRetriever(stores={"love_knowledge": store}, strict_threshold=0.3)
    result = evaluate_case(RagEvalProfile.FULL, case, retriever)
    assert not result.hit_at_k
    assert result.reciprocal_rank == 0.0


def test_status_filter_profile():
    """Baseline-2 带 status 过滤，Baseline-0 不带。"""
    case = LoveEvalCase("X-01", "q", "单身", "t", ("关键词",), 1)
    store = FakeStore([
        ("关键词但状态不对", 0.95, {"status": "恋爱"}),
        ("关键词且状态正确", 0.80, {"status": "单身"}),
    ])
    retriever = UnifiedRetriever(stores={"love_knowledge": store}, strict_threshold=0.3)

    result = evaluate_case(RagEvalProfile.WITH_STATUS_FILTER, case, retriever)
    assert result.status_match_at_1, "带 status 过滤时 Top1 应为正确状态"

    result_no_filter = evaluate_case(RagEvalProfile.BASELINE_RAW, case, retriever)
    assert not result_no_filter.status_match_at_1, "不带过滤时高分错误状态会排在前面"


def test_build_retriever_per_profile():
    for profile in RagEvalProfile:
        retriever = build_retriever(profile)
        assert isinstance(retriever, UnifiedRetriever)
        assert retriever.deduplicate == profile.deduplicate


def test_evaluate_profile_metrics():
    case = LoveEvalCase("X-01", "q", "恋爱", "t", ("关键词",), 1)
    store = FakeStore([("关键词内容", 0.9, {"status": "恋爱"})])
    retriever = UnifiedRetriever(stores={"love_knowledge": store}, strict_threshold=0.3)
    metrics = evaluate_profile(RagEvalProfile.FULL, [case], retriever)
    assert isinstance(metrics, ProfileMetrics)
    assert metrics.total == 1
    assert metrics.hit_at_k == 1.0
    assert metrics.mrr_at_k == 1.0


def test_build_report_contains_metrics():
    case = LoveEvalCase("X-01", "q", "恋爱", "t", ("关键词",), 1)
    store = FakeStore([("关键词内容", 0.9, {"status": "恋爱"})])
    metrics = []
    for profile in RagEvalProfile:
        retriever = build_retriever(profile)
        metrics.append(evaluate_profile(profile, [case], retriever))
    report = build_report(metrics, 1)
    assert "Hit@5" in report
    assert "MRR@5" in report
    assert "StatusAcc@1" in report
    assert "Baseline-0" in report
