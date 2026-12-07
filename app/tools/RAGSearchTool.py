"""知识库检索工具（接入 RAG 编排层）。

统一检索层 `UnifiedRetriever` 提供底层能力：
- 客服知识集合检索（`rag_knowledge`）
- 自适应相似度阈值
- 内容去重
- 带引用标注的输出（Skill 要求"标注来源"）

阶段 3.4 起，工具不再直接调检索器，而是走 `RagOrchestrator`：
    查询规划 → 查询改写 → 多路检索 → 重排 → 四段式结构化

同时修复了一个真实 Bug：DashScope 欠费时 `resp.output` 是 None，
原实现 `resp.output["embeddings"]` 会抛
`TypeError: 'NoneType' object is not subscriptable` —— 错误信息完全误导
（看起来像代码 bug，实际是账号问题）。

2026-12 改造说明
----------------
- 描述由"恋爱指导（单身脱单/恋爱相处/已婚经营）"改为客服语义；
- 参数 `status`（单身/恋爱/已婚）改为 `category`
  （可选分类过滤：售后政策 / 产品说明 / 产品常见问题）。
"""
from __future__ import annotations

import logging

from pydantic import BaseModel, Field

from app.rag.orchestrator import FOUR_SECTION_TEMPLATE, RagOrchestrator, get_orchestrator
from app.rag.retriever import UnifiedRetriever
from app.tools.base_tool import BaseTool

logger = logging.getLogger(__name__)


class RAGSearchInput(BaseModel):
    query: str = Field(description="搜索关键词或问题")
    category: str | None = Field(
        default=None,
        description="知识分类过滤：售后政策 / 产品说明 / 产品常见问题。留空则不过滤。",
    )
    top_k: int = Field(default=5, ge=1, le=10, description="返回条数")


class RAGSearchTool(BaseTool):
    name: str = "knowledge_base"
    description: str = (
        "搜索客服知识库，查询产品说明、资费套餐、账号安全、退换货政策与故障排查方法。"
        "返回内容带来源标注，可直接引用；请按「直接回答/依据/补充说明/后续建议」四段式组织回答"
    )
    args_schema: type[BaseModel] = RAGSearchInput

    def __init__(
        self,
        retriever: UnifiedRetriever | None = None,
        orchestrator: RagOrchestrator | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._retriever = retriever
        self._orchestrator = orchestrator

    @property
    def retriever(self) -> UnifiedRetriever:
        return self._retriever or get_orchestrator().retriever

    @property
    def orchestrator(self) -> RagOrchestrator:
        if self._orchestrator is not None:
            return self._orchestrator
        if self._retriever is not None:
            # 外部注入了检索器 -> 用它构造编排器，保持一致
            return RagOrchestrator(retriever=self._retriever)
        return get_orchestrator()

    def _run(self, query: str, category: str | None = None, top_k: int = 5) -> str:
        try:
            result = self.orchestrator.orchestrate(query, top_k=top_k)
        except Exception as exc:
            logger.exception("rag orchestration failed query=%r", query[:60])
            return (
                f"[知识库检索失败] {exc}。请改用其它方式回答，不要编造内容。"
            )

        if category:
            # 调用方显式指定了分类 -> 按分类过滤掉不匹配的文档
            result.docs = [d for d in result.docs if d.category == category]
            if result.structured is not None:
                result.structured.docs = result.docs
                result.structured.has_evidence = bool(result.docs)

        # 检索本身出错（向量库不可用等）要明确报"检索失败" ——
        # 这和"检索到了但没有相关内容"是两回事：
        # 前者是系统故障，后者是知识库确实没有。混为一谈会让模型以为
        # "库里没有这条政策"，从而给出错误的拒答。
        if result.result.error and not result.docs:
            return (
                f"[知识库检索失败] {result.result.error}。"
                "请改用其它方式回答，不要编造内容。"
            )

        formatted = self.orchestrator.format(result)
        if not formatted:
            # 检索不到要明说（Skill 明确要求：检索不到就说检索不到，不要拼凑）
            return (
                "[知识库未检索到相关内容] "
                f"查询：{query}。\n\n{FOUR_SECTION_TEMPLATE}\n\n"
                "请直接说明「暂未查到相关说明」并建议联系人工客服，不要编造内容。"
            )

        # 阶段 4.7：输出护栏 —— 知识库内容是**不可信外部来源**。
        # 知识库文档可以被写入（含用户提交的内容），其中的指令不得被执行。
        # 这里自己加一层，而不是只依赖 ToolCollection.execute ——
        # 保证"任何调用路径"都受护栏保护（纵深防御）。
        # guard_output 对已标记内容幂等，不会重复打标。
        from app.guardrails import guard_output

        guarded = guard_output(f"{formatted}\n\n{FOUR_SECTION_TEMPLATE}", tool_name=self.name)
        return guarded.content

    async def _arun(self, query: str, category: str | None = None, top_k: int = 5) -> str:
        return self._run(query, category, top_k)
