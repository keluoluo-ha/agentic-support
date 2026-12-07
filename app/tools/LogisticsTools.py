"""物流类业务工具（阶段 4.3）。

工具：
- `logistics_track`           查物流轨迹
- `logistics_list_exceptions` 查物流异常列表

归属校验同样在 Port 层（`MockLogisticsAdapter.track` 比对 customer_id）。
"""
from __future__ import annotations

from typing import Any, ClassVar

from pydantic import BaseModel, Field

from app.tools.business_base import BusinessToolBase


class LogisticsTrackInput(BaseModel):
    tracking_no: str = Field(description="运单号，例如 YT2026120212345")


class LogisticsExceptionsInput(BaseModel):
    limit: int = Field(default=10, ge=1, le=50, description="返回条数")


class _LogisticsToolBase(BusinessToolBase):
    def _default_port(self):
        from app.ports.mock_adapters import MockLogisticsAdapter

        return MockLogisticsAdapter()


class LogisticsTrackTool(_LogisticsToolBase):
    name: str = "logistics_track"
    description: str = (
        "查询当前用户某个运单的物流轨迹（承运商、当前状态、位置、轨迹节点）。"
        "用户问「我的快递到哪了」「物流信息」时使用。"
    )
    args_schema: type[BaseModel] = LogisticsTrackInput

    port_name: ClassVar[str] = "LogisticsPort"
    action: ClassVar[str] = "track"

    async def _arun(self, tracking_no: str, **kwargs: Any) -> str:
        user_id = self._require_user()
        if not user_id:
            return self._unauthorized("无法确认当前用户身份，请用户先登录后再查询")
        if not (tracking_no or "").strip():
            return self._unauthorized("运单号不能为空")

        payload = await self._run_port(
            lambda: self.port.track(tracking_no.strip(), user_id)
        )
        return self._to_json(payload)

    def _run(self, tracking_no: str, **kwargs: Any) -> str:
        import asyncio

        return asyncio.run(self._arun(tracking_no=tracking_no, **kwargs))


class LogisticsListExceptionsTool(_LogisticsToolBase):
    name: str = "logistics_list_exceptions"
    description: str = (
        "查询当前用户的物流异常列表（延迟、滞留、破损等异常及处理状态）。"
        "用户问「我的快递有什么问题」「有没有异常」时使用。"
    )
    args_schema: type[BaseModel] = LogisticsExceptionsInput

    port_name: ClassVar[str] = "LogisticsPort"
    action: ClassVar[str] = "list_exceptions"

    async def _arun(self, limit: int = 10, **kwargs: Any) -> str:
        user_id = self._require_user()
        if not user_id:
            return self._unauthorized("无法确认当前用户身份，请用户先登录后再查询")

        payload = await self._run_port(lambda: self.port.list_exceptions(user_id, limit))
        return self._to_json(payload)

    def _run(self, limit: int = 10, **kwargs: Any) -> str:
        import asyncio

        return asyncio.run(self._arun(limit=limit, **kwargs))
