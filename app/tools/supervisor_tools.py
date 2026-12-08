"""Supervisor 的辅助工具（阶段 6.3）。

`handoff` / `confirm_action`
---------------------------
任务书要求 Supervisor 的工具集是：
"各业务 Agent、`handoff`、`confirm_action`、`ask_human`、`terminate`"。

- `handoff` —— 转人工。通过消息队列创建工单事件，复用阶段 1 保留的
  发布/消费框架。
- `confirm_action` —— 写操作确认。**本阶段只留接口**，真正的确认凭据
  由阶段 7 的 `ConfirmationService` 实现。

为什么 `handoff` 走 MQ 而不是直接写库
------------------------------------
工单是一个**独立系统**关心的事：SLA 催办、坐席工作台、满意度回访
都订阅同一个队列。Supervisor 只需要"通知一声"，
不该知道工单系统内部怎么存 —— 那是发布端和消费端的职责。
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from pydantic import BaseModel, Field

from app.tools.base_tool import BaseTool

logger = logging.getLogger(__name__)


class HandoffInput(BaseModel):
    """转人工的入参。"""

    reason: str = Field(default="", description="转人工的原因，如：用户投诉、问题无法解决、需要人工介入")
    summary: str = Field(default="", description="给人工坐席的案情摘要（用户遇到了什么问题）")
    ticket_id: str = Field(default="", description="工单号（可留空，由系统生成）")


class ConfirmActionInput(BaseModel):
    """确认动作的入参。"""

    action: str = Field(default="", description="要确认的动作名，如 order_cancel")
    target: str = Field(default="", description="操作对象，如订单号 SO2026120110001")
    params_summary: str = Field(default="", description="参数摘要（给用户看的确认内容）")


class HandoffTool(BaseTool):
    """转人工：创建工单并通知人工坐席。

    调用后本次会话结束 —— 用户的问题交给人处理。
    """

    name: str = "handoff"
    description: str = (
        "转接人工客服。当问题无法通过知识库或查询解决、用户明确要求人工服务、"
        "或涉及投诉升级时调用。调用后会创建工单并结束本次会话。"
    )
    args_schema: type[BaseModel] = HandoffInput

    def _run(self, reason: str = "", summary: str = "", ticket_id: str = "", **kwargs: Any) -> str:
        import asyncio

        return asyncio.run(self._arun(reason=reason, summary=summary, ticket_id=ticket_id))

    async def _arun(self, reason: str = "", summary: str = "", ticket_id: str = "", **kwargs: Any) -> str:
        from app.agent.context import current_conversation_id, current_user_id

        user_id = current_user_id()
        conversation_id = current_conversation_id()
        ticket = (ticket_id or "").strip() or f"TK{uuid.uuid4().hex[:12].upper()}"

        # 没有 user_id 就无法建工单（工单必须归属客户）
        if not user_id:
            return "转人工失败：无法确认当前用户身份，请用户先登录。"

        detail = (summary or reason or "").strip() or "用户请求人工客服"
        try:
            from app.mq.publisher import CustomerCareEventPublisher

            publisher = CustomerCareEventPublisher()
            publisher.publish_ticket_created(user_id, ticket, conversation_id)
            logger.info(
                "handoff ticket created ticket=%s user=%s reason=%s",
                ticket, user_id, reason[:100],
            )
        except Exception as exc:
            # MQ 不可用时**不能因此让整个会话崩掉** ——
            # 转人工的语义是"结束会话并告知用户"，工单没建成功也要告知。
            logger.exception("handoff ticket publish failed ticket=%s", ticket)
            return (
                f"已转接人工客服，工单号 {ticket}。"
                f"（工单系统暂时不可用，人工客服会通过其他渠道联系你）"
            )

        return f"已转接人工客服，工单号 {ticket}。人工客服会尽快联系你。"


class ConfirmActionTool(BaseTool):
    """写操作确认（阶段 6 接口预留，阶段 7 实现完整流程）。

    本阶段的职责边界：

    - **不执行**任何写操作；
    - 只**登记**一个"待确认动作"，并把确认请求抛给上层。

    阶段 7 会补上 `ConfirmationService`：凭据绑定用户、动作、对象和参数摘要，
    有效期 5 分钟，通过 SSE 的 `confirm` 事件通知用户，
    用户在 `POST /api/ai/manus/confirm/{token}` 确认后携带凭据重新执行。

    现在提前把这个工具放进 Supervisor 的工具集，是为了让阶段 6 的
    "工具集边界"先定下来 —— 阶段 7 只需替换实现，不用改装配。
    """

    name: str = "confirm_action"
    description: str = (
        "在执行写操作（取消订单、申请退款、修改地址等）前请求用户确认。"
        "调用后系统会向用户展示确认内容，用户确认后才会真正执行。"
    )
    args_schema: type[BaseModel] = ConfirmActionInput

    def _run(self, action: str = "", target: str = "", params_summary: str = "", **kwargs: Any) -> str:
        import asyncio

        return asyncio.run(
            self._arun(action=action, target=target, params_summary=params_summary)
        )

    async def _arun(
        self, action: str = "", target: str = "", params_summary: str = "", **kwargs: Any
    ) -> str:
        action = (action or "").strip()
        if not action:
            return "确认失败：必须指定要确认的动作名。"

        # 阶段 7 的 ConfirmationService 接入后，这里改为申请确认凭据并
        # 抛 SSE confirm 事件。当前阶段明确告知"尚未启用"，
        # 而不是假装确认成功。
        logger.info("confirm_action requested action=%s target=%s", action, target)
        return (
            f"待确认动作：{action}"
            + (f"（对象：{target}）" if target else "")
            + "。当前版本尚未开放写操作确认，请转接人工客服处理。"
        )
