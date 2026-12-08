"""业务 Port 接口（阶段 4）。

背景
----
业务数据（客户、会员、商品、订单、物流）目前**没有一个稳定的抽象层**。
如果工具直接读数据库 / 直接调 HTTP，那么：

- 换数据源（接真 CRM）就要改工具代码；
- 测试必须连真实数据库，跑不起来也污染数据；
- **归属校验这类安全逻辑会散落在各个工具里，容易漏掉一处**。

所以按「端口与适配器」把业务能力定义成 5 个 Port：

| Port | 负责 | 主要方法 |
|---|---|---|
| `CustomerPort` | 客户档案与会员 | `get_customer` / `get_membership` / `list_service_history` |
| `ProductPort` | 商品与价格库存 | `search_products` / `get_product_detail` / `get_price_stock` |
| `OrderPort` | 订单 | `get_order` / `list_recent_orders` / `get_order_status` |
| `LogisticsPort` | 物流 | `track` / `list_exceptions` |
| `AuditPort` | 业务审计 | `record` |

设计约束
--------
1. **Port 层负责归属校验** —— `customer_id` 不匹配的订单/物流一律按
   "不存在"处理（而不是"无权限"）。理由：告诉用户"这个订单存在但不是你的"
   等于泄露了订单存在性，本身就是信息泄露。
2. **Port 层负责掩码** —— 手机号、地址、收货人姓名在 Port 返回前就掩掉，
   工具层拿到的已经是脱敏数据。脱敏放在最底层，才能保证"没有工具忘记脱敏"。
3. **时间戳语义** —— 每个查询返回 `as_of`（数据截止时间），
   模型据此能说"截至 2026-12-08 10:00 的数据"。
4. **纯同步、无 IO 框架依赖** —— 适配器可以同步也可以异步实现；
   工具层统一用 `run_in_executor` 包同步实现。

> 本阶段只提供 **Mock Adapter**（数据在 `fixtures/`）。
> 真 CRM / ERP 接入在后续阶段；接口先定死，接入时只换适配器。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol, runtime_checkable


# ---------------------------------------------------------------------------
# 通用结果类型
# ---------------------------------------------------------------------------


@dataclass
class PortResult:
    """Port 层的统一返回。

    工具层会把 ``data`` 包装成 ``{ok, data, as_of, source, error}`` 给模型看。
    """

    ok: bool
    data: Any = None
    as_of: str | None = None
    source: str = "mock"
    error: str | None = None
    error_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "data": self.data,
            "as_of": self.as_of,
            "source": self.source,
            "error": self.error,
        }


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 业务实体（结构化返回给工具层）
# ---------------------------------------------------------------------------


@dataclass
class CustomerProfile:
    """客户档案（已脱敏）。"""

    customer_id: str
    name: str
    membership_level: str
    phone_masked: str | None = None
    email_masked: str | None = None
    registered_at: str | None = None
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "customer_id": self.customer_id,
            "name": self.name,
            "membership_level": self.membership_level,
            "phone": self.phone_masked,
            "email": self.email_masked,
            "registered_at": self.registered_at,
            "tags": list(self.tags),
        }


@dataclass
class Membership:
    """会员信息。"""

    customer_id: str
    level: str
    points: int
    discount_rate: float
    expires_at: str | None = None
    benefits: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "customer_id": self.customer_id,
            "level": self.level,
            "points": self.points,
            "discount_rate": self.discount_rate,
            "expires_at": self.expires_at,
            "benefits": list(self.benefits),
        }


@dataclass
class ServiceHistoryItem:
    """一条历史服务记录（工单/咨询）。"""

    ticket_id: str
    category: str
    status: str
    created_at: str
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "category": self.category,
            "status": self.status,
            "created_at": self.created_at,
            "summary": self.summary,
        }


@dataclass
class Product:
    """商品摘要。"""

    product_id: str
    name: str
    category: str
    brand: str
    price: float
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "product_id": self.product_id,
            "name": self.name,
            "category": self.category,
            "brand": self.brand,
            "price": self.price,
            "summary": self.summary,
        }


@dataclass
class ProductDetail:
    """商品详情。"""

    product_id: str
    name: str
    category: str
    brand: str
    price: float
    specs: dict[str, str] = field(default_factory=dict)
    description: str = ""
    features: list[str] = field(default_factory=list)
    compatible_models: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "product_id": self.product_id,
            "name": self.name,
            "category": self.category,
            "brand": self.brand,
            "price": self.price,
            "specs": dict(self.specs),
            "description": self.description,
            "features": list(self.features),
            "compatible_models": list(self.compatible_models),
        }


@dataclass
class PriceStock:
    """价格与库存。"""

    product_id: str
    price: float
    original_price: float | None
    stock: int
    in_stock: bool
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "product_id": self.product_id,
            "price": self.price,
            "original_price": self.original_price,
            "stock": self.stock,
            "in_stock": self.in_stock,
            "updated_at": self.updated_at,
        }


@dataclass
class Order:
    """订单（已脱敏）。"""

    order_id: str
    customer_id: str
    status: str
    created_at: str
    paid_at: str | None
    total_amount: float
    items: list[dict[str, Any]] = field(default_factory=list)
    receiver_name_masked: str | None = None
    address_masked: str | None = None
    shipping_fee: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "customer_id": self.customer_id,
            "status": self.status,
            "created_at": self.created_at,
            "paid_at": self.paid_at,
            "total_amount": self.total_amount,
            "items": list(self.items),
            "receiver_name": self.receiver_name_masked,
            "address": self.address_masked,
            "shipping_fee": self.shipping_fee,
        }


@dataclass
class OrderStatus:
    """订单状态快照。"""

    order_id: str
    status: str
    status_detail: str
    updated_at: str
    can_cancel: bool = False
    can_refund: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "status": self.status,
            "status_detail": self.status_detail,
            "updated_at": self.updated_at,
            "can_cancel": self.can_cancel,
            "can_refund": self.can_refund,
        }


@dataclass
class TrackingInfo:
    """物流轨迹。"""

    tracking_no: str
    order_id: str
    carrier: str
    current_status: str
    location_masked: str | None = None
    events: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tracking_no": self.tracking_no,
            "order_id": self.order_id,
            "carrier": self.carrier,
            "current_status": self.current_status,
            "location": self.location_masked,
            "events": list(self.events),
        }


@dataclass
class LogisticsException:
    """物流异常。"""

    tracking_no: str
    order_id: str
    exception_type: str
    description: str
    occurred_at: str
    resolved: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "tracking_no": self.tracking_no,
            "order_id": self.order_id,
            "exception_type": self.exception_type,
            "description": self.description,
            "occurred_at": self.occurred_at,
            "resolved": self.resolved,
        }


# ---------------------------------------------------------------------------
# Port 接口
# ---------------------------------------------------------------------------


@runtime_checkable
class CustomerPort(Protocol):
    """客户与会员。"""

    def get_customer(self, customer_id: str) -> PortResult:
        """查客户档案（脱敏）。"""
        ...

    def get_membership(self, customer_id: str) -> PortResult:
        """查会员信息。"""
        ...

    def list_service_history(self, customer_id: str, limit: int = 10) -> PortResult:
        """查历史服务记录。"""
        ...


@runtime_checkable
class ProductPort(Protocol):
    """商品、价格与库存。"""

    def search_products(self, keyword: str, limit: int = 5) -> PortResult:
        """按关键词搜商品。"""
        ...

    def get_product_detail(self, product_id: str) -> PortResult:
        """查商品详情。"""
        ...

    def get_price_stock(self, product_id: str) -> PortResult:
        """查价格与库存。"""
        ...


@runtime_checkable
class OrderPort(Protocol):
    """订单。"""

    def get_order(self, order_id: str, customer_id: str) -> PortResult:
        """查订单详情。

        **归属校验在 Port 层**：`customer_id` 不匹配时返回"不存在"，
        不返回"无权限"—— 后者会泄露订单存在性。
        """
        ...

    def list_recent_orders(self, customer_id: str, limit: int = 5) -> PortResult:
        """查最近订单。"""
        ...

    def get_order_status(self, order_id: str, customer_id: str) -> PortResult:
        """查订单状态。"""
        ...

    # --- 写操作（阶段 7） ---------------------------------------------------
    # **归属校验与只读查询完全一致**：`customer_id` 不匹配一律按"不存在"处理。
    # 写操作比只读更不能泄露存在性 —— "该订单不属于你"本身就告诉了攻击者
    # 这个订单号是真实的。

    def cancel_order(self, order_id: str, customer_id: str, reason: str = "") -> PortResult:
        """取消订单。"""
        ...

    def request_refund(self, order_id: str, customer_id: str, reason: str = "") -> PortResult:
        """申请退款。"""
        ...

    def change_address(self, order_id: str, customer_id: str, address: str) -> PortResult:
        """修改收货地址。"""
        ...


@runtime_checkable
class LogisticsPort(Protocol):
    """物流。"""

    def track(self, tracking_no: str, customer_id: str) -> PortResult:
        """查物流轨迹（含归属校验）。"""
        ...

    def list_exceptions(self, customer_id: str, limit: int = 10) -> PortResult:
        """查物流异常列表。"""
        ...


@runtime_checkable
class CustomerPort(Protocol):
    """客户与会员。"""

    def get_customer(self, customer_id: str) -> PortResult:
        """查客户档案（脱敏）。"""
        ...

    def get_membership(self, customer_id: str) -> PortResult:
        """查会员信息。"""
        ...

    def list_service_history(self, customer_id: str, limit: int = 10) -> PortResult:
        """查历史服务记录。"""
        ...

    # --- 写操作（阶段 7） ---------------------------------------------------
    def update_contact(self, customer_id: str, phone: str = "", email: str = "") -> PortResult:
        """更新联系方式（手机号 / 邮箱）。

        **返回掩码后的值** —— 写完之后也不能把明文回传给模型。
        """
        ...


@runtime_checkable
class AuditPort(Protocol):
    """业务审计。"""

    def record(self, event: dict[str, Any]) -> bool:
        """写一条审计记录。返回是否成功（失败不抛异常）。"""
        ...


# ---------------------------------------------------------------------------
# 错误码（与 Agent 层的 ErrorCode 分离 —— Port 层有自己的语义）
# ---------------------------------------------------------------------------

PORT_ERROR_NOT_FOUND = "NOT_FOUND"
PORT_ERROR_FORBIDDEN = "FORBIDDEN"
PORT_ERROR_INVALID = "INVALID"
PORT_ERROR_UNAVAILABLE = "UNAVAILABLE"


def not_found(message: str, *, as_of: str | None = None) -> PortResult:
    return PortResult(
        ok=False, data=None, as_of=as_of or _now(), source="mock",
        error=message, error_code=PORT_ERROR_NOT_FOUND,
    )


def invalid(message: str, *, as_of: str | None = None) -> PortResult:
    return PortResult(
        ok=False, data=None, as_of=as_of or _now(), source="mock",
        error=message, error_code=PORT_ERROR_INVALID,
    )


def ok(data: Any, *, as_of: str | None = None, source: str = "mock") -> PortResult:
    return PortResult(ok=True, data=data, as_of=as_of or _now(), source=source, error=None)
