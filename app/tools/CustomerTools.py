"""客户类业务工具（阶段 4.3）。

工具：
- `customer_get_profile`     查客户档案（脱敏）
- `customer_get_membership`  查会员等级与权益
- `customer_list_service_history` 查历史服务记录

**所有工具的 customer_id 都来自可信的 RequestContext**，不在模型可见参数里。
模型只需要给业务参数（如 limit），归属由系统决定。
"""
from __future__ import annotations

from typing import Any, ClassVar

from pydantic import BaseModel, Field

from app.tools.business_base import BusinessToolBase


class CustomerProfileInput(BaseModel):
    """无业务参数 —— 客户身份由系统决定。"""


class CustomerMembershipInput(BaseModel):
    """无业务参数 —— 客户身份由系统决定。"""


class ServiceHistoryInput(BaseModel):
    limit: int = Field(default=10, ge=1, le=50, description="返回条数")


class _CustomerToolBase(BusinessToolBase):
    """客户工具基类。"""

    def _default_port(self):
        from app.ports.mock_adapters import MockCustomerAdapter

        return MockCustomerAdapter()


class CustomerGetProfileTool(_CustomerToolBase):
    name: str = "customer_get_profile"
    description: str = (
        "查询当前用户的客户档案（姓名、会员等级、注册时间、标签）。"
        "手机号与邮箱已脱敏。用户问「我是谁」「我的账号信息」时使用。"
    )
    args_schema: type[BaseModel] = CustomerProfileInput

    port_name: ClassVar[str] = "CustomerPort"
    action: ClassVar[str] = "get_customer"

    async def _arun(self, **kwargs: Any) -> str:
        user_id = self._require_user()
        if not user_id:
            return self._unauthorized("无法确认当前用户身份，请用户先登录后再查询")

        payload = await self._run_port(lambda: self.port.get_customer(user_id))
        return self._to_json(payload)

    def _run(self, **kwargs: Any) -> str:
        import asyncio

        return asyncio.run(self._arun(**kwargs))


class CustomerGetMembershipTool(_CustomerToolBase):
    name: str = "customer_get_membership"
    description: str = (
        "查询当前用户的会员等级、积分、折扣率、有效期与权益列表。"
        "用户问「我是什么会员」「会员有什么权益」「我能打几折」时使用。"
    )
    args_schema: type[BaseModel] = CustomerMembershipInput

    port_name: ClassVar[str] = "CustomerPort"
    action: ClassVar[str] = "get_membership"

    async def _arun(self, **kwargs: Any) -> str:
        user_id = self._require_user()
        if not user_id:
            return self._unauthorized("无法确认当前用户身份，请用户先登录后再查询")

        payload = await self._run_port(lambda: self.port.get_membership(user_id))
        return self._to_json(payload)

    def _run(self, **kwargs: Any) -> str:
        import asyncio

        return asyncio.run(self._arun(**kwargs))


class CustomerListServiceHistoryTool(_CustomerToolBase):
    name: str = "customer_list_service_history"
    description: str = (
        "查询当前用户的历史服务记录（工单号、类别、状态、时间、摘要）。"
        "用户问「我之前投诉过什么」「我的历史工单」「上次那个问题」时使用。"
    )
    args_schema: type[BaseModel] = ServiceHistoryInput

    port_name: ClassVar[str] = "CustomerPort"
    action: ClassVar[str] = "list_service_history"

    async def _arun(self, limit: int = 10, **kwargs: Any) -> str:
        user_id = self._require_user()
        if not user_id:
            return self._unauthorized("无法确认当前用户身份，请用户先登录后再查询")

        payload = await self._run_port(lambda: self.port.list_service_history(user_id, limit))
        return self._to_json(payload)

    def _run(self, limit: int = 10, **kwargs: Any) -> str:
        import asyncio

        return asyncio.run(self._arun(limit=limit, **kwargs))
