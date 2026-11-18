"""知识库检索工具（第七阶段：接入统一检索层）。

第一阶段审查发现的问题：本工具用的是**完全独立的一套检索逻辑**
（`MultiQueryRetriever` + k=3），没有阈值、没有去重、没有 status 过滤、
没有引用格式 —— 检索质量低于离线评测测的那套，导致评测结论不可信。

现在改为走统一检索层 `UnifiedRetriever`：
- 多集合（love_knowledge + rag_knowledge）
- 自适应相似度阈值
- 内容去重
- 带引用标注的输出（Skill 要求"标注来源"）

同时修复了一个真实 Bug：DashScope 欠费时 `resp.output` 是 None，
原实现 `resp.output["embeddings"]` 会抛
`TypeError: 'NoneType' object is not subscriptable` —— 错误信息完全误导
（看起来像代码 bug，实际是账号问题）。
"""
from __future__ import annotations

import logging

from pydantic import BaseModel, Field

from app.rag.retriever import RetrievalResult, UnifiedRetriever, get_retriever
from app.tools.base_tool import BaseTool

logger = logging.getLogger(__name__)


class RAGSearchInput(BaseModel):
    query: str = Field(description="搜索关键词或问题")
    status: str | None = Field(
        default=None,
        description="用户状态过滤：单身/恋爱/已婚。留空则不过滤。",
    )
    top_k: int = Field(default=3, ge=1, le=10, description="返回条数")


class RAGSearchTool(BaseTool):
    name: str = "knowledge_base"
    description: str = (
        "搜索知识库，查询恋爱指导（单身脱单/恋爱相处/已婚经营）与产品服务说明。"
        "返回内容带来源标注，可直接引用"
    )
    args_schema: type[BaseModel] = RAGSearchInput

    def __init__(self, retriever: UnifiedRetriever | None = None, **kwargs):
        super().__init__(**kwargs)
        self._retriever = retriever

    @property
    def retriever(self) -> UnifiedRetriever:
        return self._retriever or get_retriever()

    def _run(self, query: str, status: str | None = None, top_k: int = 3) -> str:
        result = self.retriever.retrieve(query, top_k=top_k, status_filter=status)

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

    async def _arun(self, query: str, status: str | None = None, top_k: int = 3) -> str:
        return self._run(query, status, top_k)
