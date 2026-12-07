"""知识库检索工具（接入统一检索层）。

统一检索层 `UnifiedRetriever` 提供：
- 客服知识集合检索（`rag_knowledge`）
- 自适应相似度阈值
- 内容去重
- 带引用标注的输出（Skill 要求"标注来源"）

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

from app.rag.retriever import RetrievalResult, UnifiedRetriever, get_retriever
from app.tools.base_tool import BaseTool

logger = logging.getLogger(__name__)


class RAGSearchInput(BaseModel):
    query: str = Field(description="搜索关键词或问题")
    category: str | None = Field(
        default=None,
        description="知识分类过滤：售后政策 / 产品说明 / 产品常见问题。留空则不过滤。",
    )
    top_k: int = Field(default=3, ge=1, le=10, description="返回条数")


class RAGSearchTool(BaseTool):
    name: str = "knowledge_base"
    description: str = (
        "搜索客服知识库，查询产品说明、资费套餐、账号安全、退换货政策与故障排查方法。"
        "返回内容带来源标注，可直接引用"
    )
    args_schema: type[BaseModel] = RAGSearchInput

    def __init__(self, retriever: UnifiedRetriever | None = None, **kwargs):
        super().__init__(**kwargs)
        self._retriever = retriever

    @property
    def retriever(self) -> UnifiedRetriever:
        return self._retriever or get_retriever()

    def _run(self, query: str, category: str | None = None, top_k: int = 3) -> str:
        result = self.retriever.retrieve(query, top_k=top_k, category_filter=category)

        if result.error and result.is_empty:
            return f"[知识库检索失败] {result.error}。请改用其它方式回答，不要编造内容。"

        formatted = self.retriever.format(result)
        if not formatted:
            # 检索不到要明说（Skill 明确要求：检索不到就说检索不到，不要拼凑）
            return (
                "[知识库未检索到相关内容] "
                f"查询：{query}。请直接基于你的理解回答，并说明这是通用建议而非知识库内容。"
            )

        relaxed_hint = ""
        if result.relaxed:
            relaxed_hint = (
                f"\n\n[检索说明：相似度较低（阈值已放宽至 {result.threshold_used:.2f}），"
                "以下内容可能与问题不完全相关，请谨慎参考]"
            )
        return f"{formatted}{relaxed_hint}"

    async def _arun(self, query: str, category: str | None = None, top_k: int = 3) -> str:
        return self._run(query, category, top_k)
