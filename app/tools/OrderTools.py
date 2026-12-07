"""订单类业务工具（阶段 4.3）。

工具：
- `order_get`           查订单详情
- `order_list_recent`   查最近订单
- `order_get_status`    查订单状态

**归属校验由 Port 层完成**（`MockOrderAdapter._find` 同时匹配 order_id 与 customer_id）。
不匹配时返回"未找到"而不是"无权限" —— 后者会泄露订单存在性。

customer_id 一律来自可信的 RequestContext，**不在模型可见参数里**：
模型无法指定"查谁的订单"。
"""
from __future__ import annotations

from typing import Any, ClassVar

from pydantic import BaseModel, Field

from app.tools.business_base import BusinessToolBase


class OrderGetInput(BaseModel):
    order_id: str = Field(description="订单号，例如 SO2026120110001")


class OrderListInput(BaseModel):
    limit: int = Field(default=5, ge=1, le=20, description="返回条数")


class OrderStatusInput(BaseModel):
    order_id: str = Field(description="订单号，例如 SO2026120110001")


class _OrderToolBase(BusinessToolBase):
    """订单工具基类。"""

    def _default_port(self):
        from app.ports.mock_adapters import MockOrderAdapter

        return MockOrderAdapter()


class OrderGetTool(_OrderToolBase):
    name: str = "order_get"
    description: str = (
        "查询当前用户某个订单的详情（商品、金额、收货信息、运单号）。"
        "收货人姓名与地址已脱敏。用户问「我的订单 SOxxx 买了什么」时使用。"
    )
    args_schema: type[BaseModel] = OrderGetInput

    port_name: ClassVar[str] = "OrderPort"
    action: ClassVar[str] = "get_order"

    async def _arun(self, order_id: str, **kwargs: Any) -> str:
        user_id = self._require_user()
        if not user_id:
            return self._unauthorized("无法确认当前用户身份，请用户先登录后再查询")
        if not (order_id or "").strip():
            return self._unauthorized("订单号不能为空")

        payload = await self._run_port(lambda: self.port.get_order(order_id.strip(), user_id))
        return self._to_json(payload)

    def _run(self, order_id: str, **kwargs: Any) -> str:
        import asyncio

        return asyncio.run(self._arun(order_id=order_id, **kwargs))


class OrderListRecentTool(_OrderToolBase):
    name: str = "order_list_recent"
    description: str = (
        "查询当前用户最近的订单列表（订单号、状态、下单时间、金额、商品名）。"
        "用户问「我最近的订单」「我买过什么」时使用。"
    )
    args_schema: type[BaseModel] = OrderListInput

    port_name: ClassVar[str] = "OrderPort"
    action: ClassVar[str] = "list_recent_orders"

    async def _arun(self, limit: int = 5, **kwargs: Any) -> str:
        user_id = self._require_user()
        if not user_id:
            return self._unauthorized("无法确认当前用户身份，请用户先登录后再查询")

        payload = await self._run_port(lambda: self.port.list_recent_orders(user_id, limit))
        return self._to_json(payload)

    def _run(self, limit: int = 5, **kwargs: Any) -> str:
        import asyncio

        return asyncio.run(self._arun(limit=limit, **kwargs))


class OrderGetStatusTool(_OrderToolBase):
    name: str = "order_get_status"
    description: str = (
        "查询当前用户某个订单的当前状态与状态说明（是否可取消、可退款）。"
        "用户问「我的订单到哪了」「还能取消吗」时使用。"
    )
    args_schema: type[BaseModel] = OrderStatusInput

    port_name: ClassVar[str] = "OrderPort"
    action: ClassVar[str] = "get_order_status"

    async def _arun(self, order_id: str, **kwargs: Any) -> str:
        user_id = self._require_user()
        if not user_id:
            return self._unauthorized("无法确认当前用户身份，请用户先登录后再查询")
        if not (order_id or "").strip():
            return self._unauthorized("订单号不能为空")

        payload = await self._run_port(
            lambda: self.port.get_order_status(order_id.strip(), user_id)
        )
        return self._to_json(payload)

    def _run(self, order_id: str, **kwargs: Any) -> str:
        import asyncio

        return asyncio.run(self._arun(order_id=order_id, **kwargs))
