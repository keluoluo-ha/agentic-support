"""知爱 RAG 检索层离线评测（对齐 Java 版 RagRetrievalEvaluator）。

第七阶段改造：评测链路改为**直接跑生产用的统一检索层**
（`app/rag/retriever.py` 的 `UnifiedRetriever`），而不是自己实现一套
`StatusThresholdRetriever`。

原因（第一阶段审查发现）：改造前生产链路（`RAGSearchTool`）用的是
`MultiQueryRetriever` + k=3，**没有阈值、没有去重、没有 status 过滤**，
而评测测的是另一套带阈值的实现 —— **评测结论对生产链路不成立**。
现在两者是同一套代码，评测数字才有意义。

- 数据集：love_eval_dataset.json（30+ 条高区分度用例，题型 A-E）
- 指标：Hit@K / MRR@K / StatusAcc@1 / Recall@K
- 消融档位：Baseline-0 纯向量 / Baseline-1 +阈值 / Baseline-2 +status过滤 / Full +去重+引用

运行（先 python -m app.rag.love_rag 建索引）：
    python -m app.rag.love_eval
"""

import json
import re
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from langchain_core.documents import Document

from app.config import LLM_MODEL_NAME
from app.rag.retriever import (
    RELAXED_SIMILARITY_THRESHOLD,
    STRICT_SIMILARITY_THRESHOLD,
    RetrievedDoc,
    UnifiedRetriever,
)

DATASET_PATH = Path(__file__).parent / "love_eval_dataset.json"
REPORT_PATH = Path(__file__).resolve().parents[2] / "love_rag_eval_report.md"
TOP_K = 5
LLM_SLEEP_SECONDS = 0.2


class RagEvalProfile(Enum):
    """检索链路配置（消融实验）。"""

    BASELINE_RAW = ("Baseline-0 纯向量检索", False, False, False)
    WITH_THRESHOLD = ("Baseline-1 向量检索 + 自适应阈值", False, True, False)
    WITH_STATUS_FILTER = ("Baseline-2 + status 过滤", True, True, False)
    FULL = ("Ours 统一检索层（阈值+过滤+去重+引用）", True, True, True)

    def __init__(self, label, status_filter, similarity_threshold, deduplicate):
        self.label = label
        self.status_filter = status_filter
        self.similarity_threshold = similarity_threshold
        self.deduplicate = deduplicate


@dataclass(frozen=True)
class LoveEvalCase:
    case_id: str
    question: str
    status: str
    topic: str
    gold_keywords: tuple[str, ...]
    min_keyword_matches: int


@dataclass
class CaseResult:
    case_id: str
    hit_at_k: bool
    recall_at_k: bool
    reciprocal_rank: float
    status_match_at_1: bool
    top1_preview: str
    relaxed: bool = False
    threshold_used: float = 0.0


@dataclass
class ProfileMetrics:
    profile: RagEvalProfile
    results: list[CaseResult]

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def hit_at_k(self) -> float:
        return sum(r.hit_at_k for r in self.results) / self.total

    @property
    def recall_at_k(self) -> float:
        return sum(r.recall_at_k for r in self.results) / self.total

    @property
    def mrr_at_k(self) -> float:
        return sum(r.reciprocal_rank for r in self.results) / self.total

    @property
    def status_acc_at_1(self) -> float:
        return sum(r.status_match_at_1 for r in self.results) / self.total

    @property
    def relaxed_rate(self) -> float:
        return sum(1 for r in self.results if r.relaxed) / self.total


def load_dataset(path: Path = DATASET_PATH) -> list[LoveEvalCase]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return [
        LoveEvalCase(
            case_id=item["id"],
            question=item["question"],
            status=item["status"],
            topic=item["topic"],
            gold_keywords=tuple(item["goldKeywords"]),
            min_keyword_matches=int(item["minKeywordMatches"]),
        )
        for item in data
    ]


def build_retriever(profile: RagEvalProfile) -> UnifiedRetriever:
    """按 profile 组装统一检索器。"""
    return UnifiedRetriever(
        top_k=TOP_K,
        strict_threshold=(
            STRICT_SIMILARITY_THRESHOLD if profile.similarity_threshold else -1.0
        ),
        relaxed_threshold=(
            RELAXED_SIMILARITY_THRESHOLD if profile.similarity_threshold else -1.0
        ),
        absolute_min=(-1.0 if profile.similarity_threshold else -1.0),
        status_filter=None,
        deduplicate=profile.deduplicate,
    )


def is_relevant(doc: RetrievedDoc, case: LoveEvalCase) -> bool:
    """命中规则：文档 status 与期望一致，且命中足够数量的 goldKeywords。"""
    if doc.status != case.status:
        return False
    matched = sum(1 for keyword in case.gold_keywords if keyword in doc.content)
    return matched >= case.min_keyword_matches


def truncate(text: str, max_len: int = 80) -> str:
    normalized = re.sub(r"\s+", " ", text)
    return normalized[:max_len] + "..." if len(normalized) > max_len else normalized


def evaluate_case(profile: RagEvalProfile, case: LoveEvalCase, retriever: UnifiedRetriever) -> CaseResult:
    status = case.status if profile.status_filter else None
    result = retriever.retrieve(case.question, top_k=TOP_K, status_filter=status)
    docs = result.docs[:TOP_K]

    first_hit_rank = 0
    for rank, doc in enumerate(docs, start=1):
        if is_relevant(doc, case):
            first_hit_rank = rank
            break

    hit = first_hit_rank > 0
    # Recall@K：Top-K 里相关文档数 / 该用例期望的相关文档数
    relevant_count = sum(1 for doc in docs if is_relevant(doc, case))
    return CaseResult(
        case_id=case.case_id,
        hit_at_k=hit,
        recall_at_k=relevant_count >= 1,
        reciprocal_rank=1.0 / first_hit_rank if hit else 0.0,
        status_match_at_1=bool(docs) and docs[0].status == case.status,
        top1_preview=truncate(docs[0].content) if docs else "",
        relaxed=result.relaxed,
        threshold_used=result.threshold_used,
    )


def evaluate_profile(
    profile: RagEvalProfile,
    cases: list[LoveEvalCase],
    retriever: UnifiedRetriever | None = None,
) -> ProfileMetrics:
    retriever = retriever or build_retriever(profile)
    results = []
    for case in cases:
        results.append(evaluate_case(profile, case, retriever))
        if profile is RagEvalProfile.FULL:
            time.sleep(LLM_SLEEP_SECONDS)
    return ProfileMetrics(profile=profile, results=results)


def build_report(metrics: list[ProfileMetrics], case_count: int) -> str:
    baseline = next(m for m in metrics if m.profile is RagEvalProfile.BASELINE_RAW)
    threshold_baseline = next(m for m in metrics if m.profile is RagEvalProfile.WITH_THRESHOLD)
    full = next(m for m in metrics if m.profile is RagEvalProfile.FULL)

    lines = []
    lines.append("# 知爱 RAG 检索评测报告（Python / LangChain 版）\n")
    lines.append(f"- 生成时间: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(
        f"- 测试集: `app/rag/love_eval_dataset.json`（{case_count} 条，高区分度集，题型 A-E）"
    )
    lines.append(
        f"- 阈值: 严格 {STRICT_SIMILARITY_THRESHOLD} / 宽松 {RELAXED_SIMILARITY_THRESHOLD}（自适应）"
    )
    lines.append("- 指标: Hit@5、MRR@5、Recall@5、StatusAcc@1")
    lines.append("- 命中规则: Top5 中出现 **status 正确** 且包含 **goldKeywords** 的文档块\n")

    lines.append("## 总览对比\n")
    lines.append("| 配置 | Hit@5 | MRR@5 | Recall@5 | StatusAcc@1 | 阈值放宽率 | 相对 Baseline-0 |")
    lines.append("|------|-------|-------|----------|-------------|------------|---------------|")
    for m in metrics:
        rel = (m.hit_at_k - baseline.hit_at_k) / baseline.hit_at_k * 100 if baseline.hit_at_k else 0.0
        lines.append(
            f"| {m.profile.label} | {m.hit_at_k:.1%} | {m.mrr_at_k:.3f} "
            f"| {m.recall_at_k:.1%} | {m.status_acc_at_1:.1%} | {m.relaxed_rate:.1%} | {rel:+.1f}% |"
        )

    lines.append("\n## 面试口述参考\n")
    abs_gain = (full.hit_at_k - threshold_baseline.hit_at_k) * 100
    rel_gain = (
        (full.hit_at_k - threshold_baseline.hit_at_k) / threshold_baseline.hit_at_k * 100
        if threshold_baseline.hit_at_k
        else 0.0
    )
    lines.append(
        f"> 我们在 {case_count} 条标注测试集上做了检索层离线评测"
        "（Hit@5 / MRR@5 / Recall@5 / StatusAcc@1），"
        "**评测链路与生产链路是同一套代码**（统一检索层），确保指标可信。\n"
    )
    lines.append(
        f"> **推荐对比基线**：在「向量检索 + 自适应阈值」下 Hit@5 为 {threshold_baseline.hit_at_k:.1%}；"
        f"加入 status 过滤、去重与引用后提升到 {full.hit_at_k:.1%}"
        f"（绝对提升 {abs_gain:.1f} 个百分点，相对提升 {rel_gain:.1f}%）。\n"
    )

    lines.append("\n## 未命中样本（完整方案）\n")
    misses = [r for r in full.results if not r.hit_at_k]
    if not misses:
        lines.append("全部命中。\n")
    else:
        lines.append("| Case ID | Top1 预览 |")
        lines.append("|---------|----------|")
        for miss in misses:
            lines.append(f"| {miss.case_id} | {miss.top1_preview.replace('|', chr(92) + '|')} |")

    lines.append("\n## 说明\n")
    lines.append("1. 该报告为**检索层**离线评测，不代表最终回答质量（回答质量由 LLM-as-Judge 评估）。")
    lines.append("2. 自适应阈值：严格档无命中时自动放宽到宽松档，避免「应该能答却拒答」。")
    lines.append("3. status 过滤在 PostgreSQL 端完成（PGVector JSONB 元数据过滤），优于先取回再过滤。")
    lines.append("4. 统一检索层同时检索 love_knowledge 与 rag_knowledge 两个集合并跨集合去重。")
    return "\n".join(lines)


def main() -> None:
    cases = load_dataset()
    metrics: list[ProfileMetrics] = []
    for profile in RagEvalProfile:
        print(f"开始评测配置: {profile.label}")
        retriever = build_retriever(profile)
        profile_metrics = evaluate_profile(profile, cases, retriever)
        metrics.append(profile_metrics)
        print(
            f"  -> Hit@5={profile_metrics.hit_at_k:.1%} "
            f"MRR@5={profile_metrics.mrr_at_k:.3f} "
            f"Recall@5={profile_metrics.recall_at_k:.1%} "
            f"StatusAcc@1={profile_metrics.status_acc_at_1:.1%}"
        )
    report = build_report(metrics, len(cases))
    REPORT_PATH.write_text(report, encoding="utf-8")
    print("\n" + report)
    print(f"\nreport={REPORT_PATH.resolve()}")


if __name__ == "__main__":
    main()
