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
    """写操作确认（阶段 7 接入真实的 `ConfirmationService`）。

    职责边界：

    - **不执行**任何写操作 —— 它只申请一张确认凭据；
    - 凭据绑定**用户 / 动作 / 对象 / 参数摘要**，有效期 5 分钟；
    - 抛 `confirm` 事件通知前端（由上层转成 SSE）。

    与业务写工具的关系
    ------------------
    业务写工具（`order_cancel` 等）自己就会申请凭据 —— 那是**主路径**，
    因为它知道确切的业务参数（参数摘要是算出来的）。

    这个工具是给**Supervisor** 用的：Supervisor 不掌握确切业务参数，
    只有"动作 + 对象 + 给用户看的摘要"。所以它提供的是一条
    "登记待确认动作"的通路。

    **Supervisor 本身不持有业务写工具**（否则它会绕过子 Agent 直接改数据，
    Multi-Agent 就退化成 Single-Agent）。所以这个工具申请出来的凭据
    不直接执行任何东西 —— 真正的执行仍由业务 Agent 用**它自己算出的
    参数摘要**走主路径。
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
        from app.agent.context import current_conversation_id, current_user_id

        action = (action or "").strip()
        if not action:
            return "确认失败：必须指定要确认的动作名。"

        user_id = current_user_id()
        if not user_id:
            # 没有可信身份就没法把凭据绑定到人 —— 不发"谁都能用"的凭据
            return "确认失败：无法确认当前用户身份，请用户先登录。"

        from app.ports.confirmation import get_confirmation_service

        service = get_confirmation_service()
        credential = service.request(
            user_id=user_id,
            action=action,
            target=(target or "").strip(),
            # 注意：这里**没有** params —— Supervisor 不掌握确切参数，
            # 所以摘要为空，代表"参数待业务 Agent 补全"。
            params=None,
            params_summary=(params_summary or "").strip(),
            conversation_id=current_conversation_id(),
        )

        # 抛 confirm 事件 —— 由 Agent 层转发到 SSE
        from app.agent.context import emit_context_event

        emit_context_event("confirm", {
            "token": credential.token,
            "action": action,
            "target": credential.target,
            "paramsSummary": credential.params_summary,
            "expiresInSeconds": credential.remaining_seconds(),
            "toolName": self.name,
        })

        logger.info(
            "confirm_action requested action=%s target=%s user=%s token=%s",
            action, target, user_id, credential.token[:8],
        )
        return (
            f"待确认动作：{action}"
            + (f"（对象：{target}）" if target else "")
            + f"。请向用户展示上述内容并请其确认（凭据 {credential.token}，"
            + f"{credential.remaining_seconds()} 秒内有效）。"
        )
