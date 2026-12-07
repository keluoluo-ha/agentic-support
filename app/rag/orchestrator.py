"""RAG 编排层（阶段 3.4）。

问题
----
改造后 `RAGSearchTool` 直接调 `UnifiedRetriever`：

    query -> 检索 -> 格式化 -> 给模型

中间缺了几步，导致客服场景的检索质量上不去：

1. **没有查询规划** —— 用户问"我能退多少钱"，检索器不知道该用哪个
   category 去过滤，也不知道这其实包含两个子问题（能退多少 + 怎么退）。
2. **没有查询改写** —— 用户说"这玩意儿怎么退"，向量检索匹配不上
   "退换货政策"这个词。
3. **没有重排** —— 检索返回的是"相似度序"，但相似度高 ≠ 最该引用。
   客服场景里，**政策类**文档应该优先于 FAQ 类。
4. **输出没有结构化** —— 检索结果直接塞给模型，模型自由发挥，
   经常漏掉"注明依据"这一步（Skill 明确要求）。

方案
----
``RagOrchestrator`` 把检索变成一条**可编排、可观测**的流水线：

    查询规划 (QueryPlan)
      -> 查询改写 (多路查询)
      -> 检索 (复用 UnifiedRetriever)
      -> 重排 (Reranker)
      -> 四段式结构化 (StructuredAnswer)

**四段式**输出（写进 Skill 规范，模型照着填）：

    ① 直接回答   —— 先给结论，用户最关心的
    ② 依据       —— 引用了哪份文档的哪一节
    ③ 补充说明   —— 条件限制、注意事项
    ④ 后续建议   —— 下一步做什么 / 是否需要人工

为什么强制四段式：
客服回答最常见的两个失误是「说了结论但说不清依据」和
「漏掉条件限制导致用户误操作」。四段式把这两点变成**结构上的必填项**，
而不是靠模型自觉。

设计约束
--------
- **复用现有检索层**：不重写向量检索，只在其上加编排；
- **best-effort**：规划/改写/重排任一环失败，降级到"直接检索"；
- **零额外 LLM 调用**（默认）：规划用规则做，不引入成本。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from app.rag.keyword_enricher import MyKeywordEnricher
from app.rag.query_expander import QueryExpander
from app.rag.retriever import (
    ABSOLUTE_MIN_SIMILARITY,
    RELAXED_SIMILARITY_THRESHOLD,
    STRICT_SIMILARITY_THRESHOLD,
    RetrievedDoc,
    RetrievalResult,
    UnifiedRetriever,
    get_retriever,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 分类
# ---------------------------------------------------------------------------
CATEGORY_AFTER_SALES = "售后政策"
CATEGORY_PRODUCT = "产品说明"
CATEGORY_FAQ = "产品常见问题"

ALL_CATEGORIES = (CATEGORY_AFTER_SALES, CATEGORY_PRODUCT, CATEGORY_FAQ)

# 意图 -> 倾向的分类（规划时用来选 category 过滤器）
_CATEGORY_HINTS: list[tuple[str, str]] = [
    # 售后政策
    ("退款", CATEGORY_AFTER_SALES), ("退货", CATEGORY_AFTER_SALES),
    ("换货", CATEGORY_AFTER_SALES), ("退换货", CATEGORY_AFTER_SALES),
    ("退钱", CATEGORY_AFTER_SALES), ("售后", CATEGORY_AFTER_SALES),
    ("保修", CATEGORY_AFTER_SALES), ("维修", CATEGORY_AFTER_SALES),
    ("投诉", CATEGORY_AFTER_SALES), ("发票", CATEGORY_AFTER_SALES),
    ("开票", CATEGORY_AFTER_SALES), ("试用", CATEGORY_AFTER_SALES),
    ("订阅", CATEGORY_AFTER_SALES), ("续费", CATEGORY_AFTER_SALES),
    # 产品说明
    ("功能", CATEGORY_PRODUCT), ("参数", CATEGORY_PRODUCT),
    ("规格", CATEGORY_PRODUCT), ("型号", CATEGORY_PRODUCT),
    ("配置", CATEGORY_PRODUCT), ("支持", CATEGORY_PRODUCT),
    ("兼容", CATEGORY_PRODUCT), ("区别", CATEGORY_PRODUCT),
    ("对比", CATEGORY_PRODUCT), ("怎么用", CATEGORY_PRODUCT),
    ("怎么设置", CATEGORY_PRODUCT),
    # FAQ
    ("怎么", CATEGORY_FAQ), ("为什么", CATEGORY_FAQ),
    ("报���", CATEGORY_FAQ), ("异常", CATEGORY_FAQ),
    ("故障", CATEGORY_FAQ), ("无法", CATEGORY_FAQ),
    ("不能", CATEGORY_FAQ), ("失败", CATEGORY_FAQ),
    ("排查", CATEGORY_FAQ), ("卡住", CATEGORY_FAQ),
]


# ---------------------------------------------------------------------------
# 查询规划
# ---------------------------------------------------------------------------
@dataclass
class QueryPlan:
    """一次检索的查询计划。"""

    original_query: str
    # 规划出的子查询（原始问题 + 拆解出的意图）
    sub_queries: list[str] = field(default_factory=list)
    # 目标分类（None = 不过滤）
    target_category: str | None = None
    # 是否应该检索（False = 这类问题不需要查知识库）
    should_retrieve: bool = True
    # 规划说明（记入 Trace）
    reason: str = ""
    # 规划到的意图标签
    intents: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_query": self.original_query,
            "sub_queries": list(self.sub_queries),
            "target_category": self.target_category,
            "should_retrieve": self.should_retrieve,
            "reason": self.reason,
            "intents": list(self.intents),
        }


class QueryPlanner:
    """查询规划器（规则实现，零 LLM 调用）。

    做什么：
    1. **判断要不要检索** —— 寒暄、纯闲聊不需要查知识库（省一次检索）；
    2. **选分类** —— 根据意图关键词选 category 过滤，提高精度；
    3. **拆子查询** —— 一句话含多个意图时拆开，分别检索再合并。
    """

    # 不需要检索的模式（寒暄 / 纯确认）
    _NO_RETRIEVE_PATTERNS = [
        re.compile(r"^(你好|您好|hi|hello|在吗|在么|谢谢|多谢|好的|嗯|ok|OK)[!！。.？?，,]*$"),
        re.compile(r"^(你是谁|你叫什么|你能做什么|你会什么)"),
    ]

    def __init__(self, enricher: MyKeywordEnricher | None = None) -> None:
        self.enricher = enricher or MyKeywordEnricher()

    def plan(self, query: str) -> QueryPlan:
        text = (query or "").strip()
        if not text:
            return QueryPlan(original_query="", should_retrieve=False, reason="空查询")

        # ① 要不要检索
        for pattern in self._NO_RETRIEVE_PATTERNS:
            if pattern.search(text):
                return QueryPlan(
                    original_query=text,
                    sub_queries=[],
                    should_retrieve=False,
                    reason="寒暄/寒暄类，无需检索",
                )

        # ② 意图与分类
        intents, category = self._detect_intents(text)

        # ③ 子查询拆解
        sub_queries = self._split_sub_queries(text, intents)

        return QueryPlan(
            original_query=text,
            sub_queries=sub_queries,
            target_category=category,
            should_retrieve=True,
            reason=f"识别意图 {intents or ['通用']}" + (f"，限定分类 {category}" if category else ""),
            intents=intents,
        )

    @staticmethod
    def _detect_intents(text: str) -> tuple[list[str], str | None]:
        """识别意图关键词 + 倾向的分类。"""
        lowered = text.lower()
        intents: list[str] = []
        category_scores: dict[str, int] = {}

        for keyword, category in _CATEGORY_HINTS:
            if keyword.lower() in lowered:
                if keyword not in intents:
                    intents.append(keyword)
                category_scores[category] = category_scores.get(category, 0) + 1

        # 选得分最高的分类；平手时不分类（避免错误过滤掉正确文档）
        category: str | None = None
        if category_scores:
            best = max(category_scores.values())
            winners = [c for c, s in category_scores.items() if s == best]
            if len(winners) == 1:
                category = winners[0]

        return intents, category

    @staticmethod
    def _split_sub_queries(text: str, intents: list[str]) -> list[str]:
        """把多意图问题拆成子查询。

        拆分点：中文标点（，、；。）和"另外/还有/顺便"这类连接词。
        拆出来的子查询**至少 4 个字**才值得单独检索 ——
        短片段往往检索不出东西，反而拉低平均质量。
        """
        parts = re.split(r"[，,。；;！!？?]|\s+另外\s+|\s+还有\s+|\s+顺便\s+", text)
        parts = [p.strip() for p in parts if p and p.strip()]

        if len(parts) <= 1:
            return [text]

        sub_queries = [text]
        for part in parts:
            if len(part) >= 4 and part not in sub_queries:
                sub_queries.append(part)
        # 最多 3 条 —— 太多会稀释相关性，也拖慢检索
        return sub_queries[:3]


# ---------------------------------------------------------------------------
# 查询改写
# ---------------------------------------------------------------------------
class QueryRewriter:
    """查询改写器（规则实现）。

    在 `MyKeywordEnricher` 基础上补两件事：

    1. **同义扩展** —— "退钱" -> "退款"，让短口语也能命中政策文档；
    2. **意图补全** —— 补上"政策/规则/流程"这类文档标题里常出现的词。
    """

    # 口语 -> 知识库用语
    SYNONYM_MAP: dict[str, list[str]] = {
        "退钱": ["退款"],
        "不想要了": ["退货"],
        "寄回": ["退货"],
        "坏了": ["故障", "维修"],
        "用不了": ["故障", "无法使用"],
        "登不上": ["无法登录"],
        "上不去": ["无法登录"],
        "忘了密码": ["找回密码", "重置密码"],
        "多少钱": ["价格", "资费"],
        "贵": ["价格", "资费"],
        "便宜": ["价格", "资费"],
        "开票": ["发票"],
        "要发票": ["发票"],
        "多久": ["时效", "多久"],
        "几天": ["时效", "工作日"],
        "咋办": ["怎么操作", "流程"],
        "怎么弄": ["怎么操作", "流程"],
    }

    def __init__(self, enricher: MyKeywordEnricher | None = None) -> None:
        self.enricher = enricher or MyKeywordEnricher()

    def rewrite(self, query: str) -> list[str]:
        """产出多个改写查询（原始 + 各个改写）。"""
        original = (query or "").strip()
        if not original:
            return []

        variants: list[str] = [original]
        lowered = original.lower()

        # 按口语词**长度降序**处理 —— 否则 "退钱" 会先被短词 "退" 命中，
        # 替换成 "退款钱" 这种半成品。
        for colloquial in sorted(self.SYNONYM_MAP, key=len, reverse=True):
            if colloquial.lower() not in lowered:
                continue
            for term in self.SYNONYM_MAP[colloquial]:
                if colloquial.lower() == lowered:
                    # 整个查询就是这个口语词 -> 直接用正式词，不做替换
                    variant = term
                else:
                    variant = original.replace(colloquial, term)
                if variant != original and variant not in variants:
                    variants.append(variant)

        # 关键词增强（原有的 MyKeywordEnricher）
        enriched = self.enricher.enrich(original)
        if enriched not in variants:
            variants.append(enriched)

        return variants[:4]


# ---------------------------------------------------------------------------
# 重排
# ---------------------------------------------------------------------------
@dataclass
class RerankContext:
    """重排上下文。"""

    query: str = ""
    target_category: str | None = None


class Reranker:
    """重排器。

    打分 = 相似度 × 权重 + 分类匹配加成 + 关键词覆盖加成

    **分类匹配加成**是客服场景的关键：用户问"退款政策"时，
    一条 category="产品常见问题" 的文档即使字面相似度更高，
    也不该排在 category="售后政策" 的文档前面 ——
    因为"该引用哪份文档"本身就是答案质量的一部分。

    **关键词覆盖加成**：文档里出现了查询里的关键业务词
    （退款/发票/登录…）时加分 —— 向量相似度对这类**高区分度词**
    反而不够敏感。
    """

    # 分类匹配加成
    CATEGORY_BONUS = 0.12
    # 关键词覆盖加成（每个命中）
    KEYWORD_BONUS = 0.03
    # 关键词覆盖加成上限
    KEYWORD_BONUS_CAP = 0.10
    # 来源多样性：同一份文档最多取几条
    MAX_PER_SOURCE = 2

    # 高区分度业务词
    KEY_TERMS = (
        "退款", "退货", "换货", "发票", "登录", "密码", "账号", "注销",
        "套餐", "资费", "续费", "试用", "订单", "物流", "报���", "故障",
        "余额", "扣费", "实名", "绑定", "工单",
    )

    def rerank(
        self,
        docs: Iterable[RetrievedDoc],
        context: RerankContext | None = None,
    ) -> list[RetrievedDoc]:
        context = context or RerankContext()
        scored = [(doc, self._score(doc, context)) for doc in docs]
        # 稳定排序：分数降序，同分保持原顺序
        scored.sort(key=lambda item: item[1], reverse=True)
        return [doc for doc, _score in scored]

    def _score(self, doc: RetrievedDoc, context: RerankContext) -> float:
        score = doc.score

        # 分类匹配加成
        if context.target_category and doc.category == context.target_category:
            score += self.CATEGORY_BONUS

        # 关键词覆盖加成
        # 命中条件：业务词同时出现在**查询**和**文档**里。
        # 只看文档不看查询会误判（每篇售后文档都含"退款"）；
        # 只看查询不看文档等于按词命中而非相关性。
        if doc.content and context.query:
            hits = sum(
                1
                for term in self.KEY_TERMS
                if term in doc.content and term in context.query
            )
            score += min(hits * self.KEYWORD_BONUS, self.KEYWORD_BONUS_CAP)

        return score

    @staticmethod
    def limit_per_source(docs: list[RetrievedDoc], max_per_source: int = 2) -> list[RetrievedDoc]:
        """限制同一份来源最多贡献几条 —— 避免一条文档霸屏。

        客服场景里用户问一个具体问题，答案通常来自 1-2 份文档；
        让一份长文档的多个分块占满 top-k 会挤掉其它有用的依据。
        """
        counts: dict[str, int] = {}
        result: list[RetrievedDoc] = []
        for doc in docs:
            key = doc.source or doc.fingerprint
            count = counts.get(key, 0)
            if count >= max_per_source:
                continue
            counts[key] = count + 1
            result.append(doc)
        return result


# ---------------------------------------------------------------------------
# 四段式结构化答案
# ---------------------------------------------------------------------------
@dataclass
class StructuredAnswer:
    """四段式结构化答案（给模型照着填的模板 + 依据）。"""

    direct_answer: str = ""      # ① 直接回答
    evidence: str = ""           # ② 依据
    caveats: str = ""            # ③ 补充说明
    next_steps: str = ""        # ④ 后续建议
    # 支撑本答案的检索结果
    docs: list[RetrievedDoc] = field(default_factory=list)
    # 是否有依据（False = 检索不到，应明说）
    has_evidence: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "direct_answer": self.direct_answer,
            "evidence": self.evidence,
            "caveats": self.caveats,
            "next_steps": self.next_steps,
            "has_evidence": self.has_evidence,
            "doc_count": len(self.docs),
        }


# 四段式模板（注入 Skill 上下文，模型照着填）
FOUR_SECTION_TEMPLATE = """## 回答结构要求（必须按这四段组织）

回答检索类问题时，严格按以下四段组织，缺段视为回答不完整：

① **直接回答** —— 先给结论，一句话说清用户问的是什么、答案是什么。
② **依据** —— 注明依据哪份文档（用检索结果里的"来源"标注）。
③ **补充说明** —— 条款的条件限制、适用范围、注意事项。
④ **后续建议** —— 用户下一步该做什么；是否需要联系人工客服。

若知识库没有检索到相关内容：
- 只输出「暂未查到相关说明」+ 建议联系人工客服；
- **不要**用相近内容拼凑答案，②③④ 段留空即可。"""


# ---------------------------------------------------------------------------
# 编排器
# ---------------------------------------------------------------------------
@dataclass
class OrchestrationResult:
    """一次编排的完整结果。"""

    plan: QueryPlan
    result: RetrievalResult
    docs: list[RetrievedDoc] = field(default_factory=list)
    structured: StructuredAnswer | None = None
    # 各阶段耗时（毫秒）
    timings: dict[str, float] = field(default_factory=dict)
    # 使用的改写查询
    queries_used: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan": self.plan.to_dict(),
            "doc_count": len(self.docs),
            "queries_used": list(self.queries_used),
            "timings_ms": {k: round(v, 2) for k, v in self.timings.items()},
            "structured": self.structured.to_dict() if self.structured else None,
            "docs": [d.to_dict() for d in self.docs],
        }


class RagOrchestrator:
    """RAG 编排器。"""

    def __init__(
        self,
        retriever: UnifiedRetriever | None = None,
        *,
        planner: QueryPlanner | None = None,
        rewriter: QueryRewriter | None = None,
        reranker: Reranker | None = None,
        top_k: int = 5,
        multi_query: bool = True,
    ) -> None:
        self._retriever = retriever
        self.planner = planner or QueryPlanner()
        self.rewriter = rewriter or QueryRewriter()
        self.reranker = reranker or Reranker()
        self.top_k = top_k
        self.multi_query = multi_query

    @property
    def retriever(self) -> UnifiedRetriever:
        return self._retriever or get_retriever()

    # -- 主流程 -------------------------------------------------------------
    def orchestrate(self, query: str, *, top_k: int | None = None) -> OrchestrationResult:
        """跑完整条流水线。

        任一阶段失败都降级：
        - 规划失败 -> 直接用原查询；
        - 改写失败 -> 用原查询；
        - 检索失败 -> 返回空结果（让上层说"检索不到"）；
        - 重排失败 -> 保留检索原序。
        """
        import time

        k = top_k or self.top_k
        timings: dict[str, float] = {}

        # ① 规划
        t0 = time.time()
        try:
            plan = self.planner.plan(query)
        except Exception:
            logger.exception("query planning failed query=%r", query[:60])
            plan = QueryPlan(original_query=query, sub_queries=[query], should_retrieve=True,
                             reason="规划失败，降级为直接检索")
        timings["plan"] = (time.time() - t0) * 1000

        if not plan.should_retrieve:
            return OrchestrationResult(
                plan=plan,
                result=RetrievalResult(query=query),
                docs=[],
                structured=StructuredAnswer(has_evidence=False),
                timings=timings,
            )

        # ② 改写（多路查询）
        t0 = time.time()
        queries = self._build_queries(plan)
        timings["rewrite"] = (time.time() - t0) * 1000

        # ③ 检索
        t0 = time.time()
        merged, combined = self._retrieve_all(queries, plan, k)
        timings["retrieve"] = (time.time() - t0) * 1000

        # ④ 重排
        t0 = time.time()
        try:
            ranked = self.reranker.rerank(
                merged,
                RerankContext(query=plan.original_query, target_category=plan.target_category),
            )
            ranked = self.reranker.limit_per_source(ranked, self.reranker.MAX_PER_SOURCE)
            ranked = ranked[:k]
        except Exception:
            logger.exception("rerank failed query=%r", query[:60])
            ranked = merged[:k]
        timings["rerank"] = (time.time() - t0) * 1000

        # ⑤ 四段式结构化
        structured = self._build_structured(ranked, plan)

        return OrchestrationResult(
            plan=plan,
            result=combined,
            docs=ranked,
            structured=structured,
            timings=timings,
            queries_used=queries,
        )

    # -- 各阶段 -------------------------------------------------------------
    def _build_queries(self, plan: QueryPlan) -> list[str]:
        """构造要检索的查询列表。"""
        queries: list[str] = []

        if self.multi_query:
            for sub in plan.sub_queries or [plan.original_query]:
                queries.extend(self._safe_rewrite(sub))
        else:
            queries.extend(self._safe_rewrite(plan.original_query))

        # 去重 + 限量
        unique: list[str] = []
        seen: set[str] = set()
        for q in queries:
            normalized = " ".join(q.split()).casefold()
            if normalized and normalized not in seen:
                seen.add(normalized)
                unique.append(q)
            if len(unique) >= 6:
                break
        return unique or [plan.original_query]

    def _safe_rewrite(self, query: str) -> list[str]:
        try:
            return self.rewriter.rewrite(query)
        except Exception:
            logger.exception("query rewrite failed query=%r", query[:60])
            return [query]

    def _retrieve_all(
        self,
        queries: list[str],
        plan: QueryPlan,
        k: int,
    ) -> tuple[list[RetrievedDoc], RetrievalResult]:
        """多路检索并合并（按内容指纹去重）。

        合并策略：**按分数取并集**，而不是把各路结果拼接 ——
        拼接会让第一路的噪声挤掉后面几路的好结果。
        """
        merged: dict[str, RetrievedDoc] = {}
        combined = RetrievalResult(query=plan.original_query)
        relaxed = False
        threshold_used = 0.0
        error: str | None = None

        for query in queries:
            try:
                result = self.retriever.retrieve(
                    query,
                    top_k=k,
                    category_filter=plan.target_category,
                )
            except Exception:
                logger.exception("retrieve failed query=%r", query[:60])
                continue
            if result.error and result.is_empty:
                error = result.error
                continue
            relaxed = relaxed or result.relaxed
            threshold_used = max(threshold_used, result.threshold_used)
            for doc in result.docs:
                existing = merged.get(doc.fingerprint)
                if existing is None or doc.score > existing.score:
                    merged[doc.fingerprint] = doc

        docs = sorted(merged.values(), key=lambda d: d.score, reverse=True)
        combined.docs = docs
        combined.relaxed = relaxed
        combined.threshold_used = threshold_used
        combined.error = error
        return docs, combined

    def _build_structured(
        self,
        docs: list[RetrievedDoc],
        plan: QueryPlan,
    ) -> StructuredAnswer:
        """构造四段式答案骨架。

        这里**不生成答案文本** —— 生成是模型的事。
        本方法只负责：
        - 判断有没有依据（没有 -> 让模型说"查不到"）；
        - 整理引用清单（② 依据段要用的来源标注）。
        """
        if not docs:
            return StructuredAnswer(has_evidence=False)

        citations = []
        seen = set()
        for doc in docs:
            if doc.citation in seen:
                continue
            seen.add(doc.citation)
            citations.append(doc.citation)

        return StructuredAnswer(
            evidence="；".join(citations[:3]),
            docs=docs,
            has_evidence=True,
        )

    # -- 输出 ---------------------------------------------------------------
    def format(self, result: OrchestrationResult, *, max_chars: int = 4000) -> str:
        """把编排结果格式化成给模型看的文本。"""
        if not result.docs:
            return (
                "[知识库未检索到相关内容] "
                f"查询：{result.plan.original_query}。"
                "请直接说明「暂未查到相关说明」并建议联系人工客服，不要编造。"
            )

        blocks: list[str] = []
        used = 0
        for index, doc in enumerate(result.docs, start=1):
            content = doc.content.strip()
            if not content:
                continue
            header = f"[{index}] 来源：{doc.citation}"
            if doc.category:
                header += f"（分类：{doc.category}）"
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

        hint = ""
        if result.result.relaxed:
            hint = (
                f"\n\n[检索说明：相似度较低（阈值已放宽至 "
                f"{result.result.threshold_used:.2f}），以下内容可能与问题不完全相关，请谨慎参考]"
            )
        return "\n\n".join(blocks) + hint


# 全局默认编排器
_orchestrator: RagOrchestrator | None = None


def get_orchestrator() -> RagOrchestrator:
    """获取全局 RAG 编排器。"""
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = RagOrchestrator()
    return _orchestrator
