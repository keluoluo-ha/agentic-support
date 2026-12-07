"""商品类业务工具（阶段 4.3）。

工具：
- `product_search`       搜商品
- `product_get_detail`   查商品详情
- `product_get_price_stock` 查价格与库存

商品数据是**公开的**（`data_scope=public`）—— 任何人都能查，
不需要归属校验。价格与库存是实时数据，工具返回带 `as_of` 时间戳。
"""
from __future__ import annotations

from typing import Any, ClassVar

from pydantic import BaseModel, Field

from app.tools.business_base import BusinessToolBase


class ProductSearchInput(BaseModel):
    keyword: str = Field(description="搜索关键词，例如「降噪耳机」「充电器」")
    limit: int = Field(default=5, ge=1, le=20, description="返回条数")


class ProductDetailInput(BaseModel):
    product_id: str = Field(description="商品 ID，例如 P-A1001")


class PriceStockInput(BaseModel):
    product_id: str = Field(description="商品 ID，例如 P-A1001")


class _ProductToolBase(BusinessToolBase):
    def _default_port(self):
        from app.ports.mock_adapters import MockProductAdapter

        return MockProductAdapter()


class ProductSearchTool(_ProductToolBase):
    name: str = "product_search"
    description: str = (
        "按关键词搜索商品，返回商品 ID、名称、品牌、价格与简介。"
        "用户问「有没有降噪耳机」「推荐个充电器」时使用。"
    )
    args_schema: type[BaseModel] = ProductSearchInput

    port_name: ClassVar[str] = "ProductPort"
    action: ClassVar[str] = "search_products"

    async def _arun(self, keyword: str, limit: int = 5, **kwargs: Any) -> str:
        if not (keyword or "").strip():
            return self._unauthorized("搜索关键词不能为空")

        payload = await self._run_port(
            lambda: self.port.search_products(keyword.strip(), limit)
        )
        return self._to_json(payload)

    def _run(self, keyword: str, limit: int = 5, **kwargs: Any) -> str:
        import asyncio

        return asyncio.run(self._arun(keyword=keyword, limit=limit, **kwargs))


class ProductGetDetailTool(_ProductToolBase):
    name: str = "product_get_detail"
    description: str = (
        "查询商品详情（完整规格参数、功能特性、兼容机型、详细描述）。"
        "用户问「这个产品的参数是什么」「支不支持 iPhone」时使用。"
    )
    args_schema: type[BaseModel] = ProductDetailInput

    port_name: ClassVar[str] = "ProductPort"
    action: ClassVar[str] = "get_product_detail"

    async def _arun(self, product_id: str, **kwargs: Any) -> str:
        if not (product_id or "").strip():
            return self._unauthorized("商品 ID 不能为空")

        payload = await self._run_port(
            lambda: self.port.get_product_detail(product_id.strip())
        )
        return self._to_json(payload)

    def _run(self, product_id: str, **kwargs: Any) -> str:
        import asyncio

        return asyncio.run(self._arun(product_id=product_id, **kwargs))


class ProductGetPriceStockTool(_ProductToolBase):
    name: str = "product_get_price_stock"
    description: str = (
        "查询商品当前价格、原价与库存数量（含是否现货）。"
        "价格与库存为实时数据，返回值带数据截止时间，用户问「多少钱」「有货吗」时使用。"
    )
    args_schema: type[BaseModel] = PriceStockInput

    port_name: ClassVar[str] = "ProductPort"
    action: ClassVar[str] = "get_price_stock"

    async def _arun(self, product_id: str, **kwargs: Any) -> str:
        if not (product_id or "").strip():
            return self._unauthorized("商品 ID 不能为空")

        payload = await self._run_port(
            lambda: self.port.get_price_stock(product_id.strip())
        )
        return self._to_json(payload)

    def _run(self, product_id: str, **kwargs: Any) -> str:
        import asyncio

        return asyncio.run(self._arun(product_id=product_id, **kwargs))
