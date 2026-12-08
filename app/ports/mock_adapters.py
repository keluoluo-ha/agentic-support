"""Mock 业务适配器（阶段 4）。

数据来自 `fixtures/business_data.json`。这些适配器**不是"假的数据"** ——
它们完整实现了生产适配器必须具备的两条关键性质：

1. **归属校验** —— 订单/物流只能被其所属客户查询到。
   越权访问返回"不存在"（而不是"无权限"），避免泄露订单存在性。
2. **掩码** —— 手机号、地址、收货人姓名在返回前就掩掉。

这两条性质如果只在工具层做，很容易漏掉某个工具；放在 Port 层，
所有工具自动继承 —— **"没有工具忘记脱敏"比"每个工具都记得脱敏"可靠**。

> 真 CRM / ERP 接入时，只需实现同样的 Port 接口，工具层不用改。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.ports import (
    CustomerProfile,
    CustomerPort,
    LogisticsException,
    LogisticsPort,
    Membership,
    Order,
    OrderPort,
    OrderStatus,
    PortResult,
    PriceStock,
    Product,
    ProductComparison,
    ProductDetail,
    ProductPort,
    ServiceHistoryItem,
    invalid,
    not_found,
    ok,
)

logger = logging.getLogger(__name__)

FIXTURES_PATH = Path(__file__).parent.parent.parent / "fixtures" / "business_data.json"


# ---------------------------------------------------------------------------
# 掩码
# ---------------------------------------------------------------------------


def mask_phone(phone: str | None) -> str | None:
    """手机号掩码：138****8000"""
    if not phone:
        return None
    digits = "".join(ch for ch in phone if ch.isdigit())
    if len(digits) < 7:
        return "***"
    return f"{digits[:3]}****{digits[-4:]}"


def mask_email(email: str | None) -> str | None:
    """邮箱掩码：zh***wei@example.com"""
    if not email or "@" not in email:
        return None
    name, domain = email.split("@", 1)
    if len(name) <= 2:
        masked = f"{name[0]}*"
    else:
        masked = f"{name[:2]}***{name[-1]}"
    return f"{masked}@{domain}"


def mask_name(name: str | None) -> str | None:
    """姓名掩码：张* / 李* / 欧阳**"""
    if not name:
        return None
    if len(name) == 1:
        return name
    if len(name) == 2:
        return f"{name[0]}*"
    return f"{name[0]}{'*' * (len(name) - 2)}{name[-1]}"


def mask_address(address: str | None) -> str | None:
    """地址掩码：保留到区/县级，街道门牌打码。

    「北京市海淀区中关村大街1号」→「北京市海淀区****」
    「上海市浦东新区世纪大道100号」→「上海市浦东新区****」

    实现要点：按「市 → 区/县」的顺序找**最早**能定位到区级的那一层，
    不能简单取最后一个 marker —— 否则「北京市海淀区」会被截到
    「北京市」就停（因为"市"更靠前），丢掉区级信息。
    """
    if not address:
        return None
    # 已经打过码的（结尾是 ****）直接返回
    if address.endswith("****"):
        return address

    # 优先找区/县（更细），找不到再退回市
    for marker in ("区", "县"):
        idx = address.find(marker)
        if idx >= 0:
            return address[: idx + 1] + "****"

    idx = address.find("市")
    if idx >= 0:
        return address[: idx + 1] + "****"

    return "****"


# ---------------------------------------------------------------------------
# 数据加载
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def load_fixtures() -> dict[str, Any]:
    """加载 fixture 数据（进程内缓存）。"""
    try:
        with FIXTURES_PATH.open("r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        logger.exception("load fixtures failed path=%s", FIXTURES_PATH)
        return {}


def _fixture_now() -> str:
    """fixture 的数据截止时间。

    Mock 数据是静态的，用真实当前时间会让"as_of"看起来像实时数据 ——
    那是在**对模型撒谎**。这里用一个固定的、明显早于当前的时间戳，
    让模型能看出这是样例数据。
    """
    return "2026-12-08 09:00:00"


def _extract_number(text: str) -> float | None:
    """从规格值里抽出第一个数字。

    规格值的形态："40 小时（含充电盒）" -> 40.0
                  "600 ANSI 流明"       -> 600.0
                  "IPX4"                -> 4.0（但这个维度不会下结论）
                  "USB-C x2"            -> 2.0

    抽不出来就返回 None —— 调用方据此跳过这个维度。
    """
    import re

    match = re.search(r"-?\d+(?:\.\d+)?", text or "")
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Mock 适配器
# ---------------------------------------------------------------------------


class MockCustomerAdapter(CustomerPort):
    """客户与会员（Mock）。"""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self._data = data if data is not None else load_fixtures()
        # 写操作的变更记录（测试用）：[(action, customer_id, fields)]
        self._mutations: list[dict[str, Any]] = []

    def get_customer(self, customer_id: str) -> PortResult:
        for row in self._data.get("customers", []):
            if row.get("customer_id") == customer_id:
                profile = CustomerProfile(
                    customer_id=customer_id,
                    name=row.get("name", ""),
                    membership_level=row.get("membership_level", "普通用户"),
                    phone_masked=mask_phone(row.get("phone")),
                    email_masked=mask_email(row.get("email")),
                    registered_at=row.get("registered_at"),
                    tags=list(row.get("tags", [])),
                )
                return ok(profile.to_dict(), as_of=_fixture_now())
        return not_found(f"未找到客户档案：{customer_id}", as_of=_fixture_now())

    def get_membership(self, customer_id: str) -> PortResult:
        for row in self._data.get("memberships", []):
            if row.get("customer_id") == customer_id:
                membership = Membership(
                    customer_id=customer_id,
                    level=row.get("level", "普通用户"),
                    points=int(row.get("points", 0)),
                    discount_rate=float(row.get("discount_rate", 1.0)),
                    expires_at=row.get("expires_at"),
                    benefits=list(row.get("benefits", [])),
                )
                return ok(membership.to_dict(), as_of=_fixture_now())
        return not_found(f"未找到会员信息：{customer_id}", as_of=_fixture_now())

    def list_service_history(self, customer_id: str, limit: int = 10) -> PortResult:
        rows = [
            r for r in self._data.get("service_history", [])
            if r.get("customer_id") == customer_id
        ]
        rows.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        items = [
            ServiceHistoryItem(
                ticket_id=r.get("ticket_id", ""),
                category=r.get("category", ""),
                status=r.get("status", ""),
                created_at=r.get("created_at", ""),
                summary=r.get("summary", ""),
            ).to_dict()
            for r in rows[:max(1, limit)]
        ]
        return ok(items, as_of=_fixture_now())

    def update_contact(self, customer_id: str, phone: str = "", email: str = "") -> PortResult:
        """更新联系方式（阶段 7 写操作）。

        **至少要给一个字段** —— 两个都空的"更新"是无效操作，
        直接拒绝（不然会写一条什么都没改的审计，看着像成功）。

        返回**掩码后**的值 —— 写完之后也不把明文回传给模型。
        """
        phone = (phone or "").strip()
        email = (email or "").strip()
        if not phone and not email:
            return invalid("请至少提供手机号或邮箱中的一项", as_of=_fixture_now())

        row = None
        for candidate in self._data.get("customers", []):
            if candidate.get("customer_id") == customer_id:
                row = candidate
                break
        if row is None:
            return not_found(f"未找到客户档案：{customer_id}", as_of=_fixture_now())

        updated: dict[str, str] = {}
        if phone:
            updated["phone"] = mask_phone(phone)
        if email:
            updated["email"] = mask_email(email)

        self._mutations.append({
            "action": "update_contact",
            "customer_id": customer_id,
            "fields": sorted(updated.keys()),
        })
        return ok({
            "customer_id": customer_id,
            "action": "update_contact",
            "updated_fields": sorted(updated.keys()),
            "phone": updated.get("phone"),
            "email": updated.get("email"),
            "updated_at": _fixture_now(),
        }, as_of=_fixture_now())


class MockProductAdapter(ProductPort):
    """商品、价格与库存（Mock）。"""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self._data = data if data is not None else load_fixtures()

    def search_products(self, keyword: str, limit: int = 5) -> PortResult:
        kw = (keyword or "").strip().lower()
        if not kw:
            return invalid("搜索关键词不能为空", as_of=_fixture_now())

        matched = []
        for row in self._data.get("products", []):
            haystack = " ".join([
                str(row.get("name", "")),
                str(row.get("category", "")),
                str(row.get("brand", "")),
                str(row.get("summary", "")),
            ]).lower()
            if kw in haystack:
                matched.append(row)

        items = [
            Product(
                product_id=r.get("product_id", ""),
                name=r.get("name", ""),
                category=r.get("category", ""),
                brand=r.get("brand", ""),
                price=float(r.get("price", 0)),
                summary=r.get("summary", ""),
            ).to_dict()
            for r in matched[: max(1, limit)]
        ]
        return ok(items, as_of=_fixture_now())

    def get_product_detail(self, product_id: str) -> PortResult:
        for row in self._data.get("products", []):
            if row.get("product_id") == product_id:
                detail = ProductDetail(
                    product_id=product_id,
                    name=row.get("name", ""),
                    category=row.get("category", ""),
                    brand=row.get("brand", ""),
                    price=float(row.get("price", 0)),
                    specs=dict(row.get("specs", {})),
                    description=row.get("description", ""),
                    features=list(row.get("features", [])),
                    compatible_models=list(row.get("compatible_models", [])),
                )
                return ok(detail.to_dict(), as_of=_fixture_now())
        return not_found(f"未找到商品：{product_id}", as_of=_fixture_now())

    def get_price_stock(self, product_id: str) -> PortResult:
        for row in self._data.get("price_stock", []):
            if row.get("product_id") == product_id:
                stock = int(row.get("stock", 0))
                info = PriceStock(
                    product_id=product_id,
                    price=float(row.get("price", 0)),
                    original_price=(
                        float(row["original_price"]) if row.get("original_price") is not None else None
                    ),
                    stock=stock,
                    in_stock=stock > 0,
                    updated_at=row.get("updated_at", ""),
                )
                return ok(info.to_dict(), as_of=_fixture_now())
        return not_found(f"未找到商品价格与库存：{product_id}", as_of=_fixture_now())

    def compare_products(self, product_ids: list[str]) -> PortResult:
        """横向对比多个商品（阶段 8.1）。

        为什么对比逻辑放在 Port 而不是工具
        --------------------------------
        对比需要**同时**拿商品详情、价格库存、规格表 —— 也就是要访问
        多个数据源。放在 Port 层意味着：

        1. 工具层不用知道"对比"要查几张表、怎么对齐维度；
        2. 真接 ERP 时，对比逻辑可能需要**多次远程调用**，
           在 Port 层合并成一次调用更省往返；
        3. 维度对齐的规则（规格 key 并集、缺失填 None）
           集中在一处，不会每个工具各写一遍。

        部分存在的语义
        --------------
        只要有一个商品找到就返回 ok，找不到的进 `missing`。
        全都不存在才 not_found —— 用户问"对比 A 和 B"，
        A 下架时正确回答是"B 的参数是这样，A 查不到"，
        而不是"对比失败"。

        highlights 的计算
        ----------------
        只对**能客观比较**的维度给结论（价格越低越好、库存越多越好、
        亮度越高越好、续航越长越好……）。规格值大多是文本
        （"半入耳"、"IPX4"），无法通用地比大小 ——
        那种维度只列值，不下结论。

        这里刻意**不下**"哪个更好"的总评 —— 那是主观推荐，
        应该由模型基于用户需求去说，不是 Port 层能定的。
        """
        ids = [pid.strip() for pid in (product_ids or []) if pid and pid.strip()]
        # 去重但保持顺序
        seen: set[str] = set()
        unique_ids: list[str] = []
        for pid in ids:
            if pid not in seen:
                seen.add(pid)
                unique_ids.append(pid)

        if not unique_ids:
            return invalid("请至少指定一个商品 ID", as_of=_fixture_now())
        if len(unique_ids) > 10:
            return invalid("一次最多对比 10 个商品", as_of=_fixture_now())

        products: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        for pid in unique_ids:
            row = next(
                (r for r in self._data.get("products", []) if r.get("product_id") == pid),
                None,
            )
            if row is None:
                missing.append(pid)
            else:
                products[pid] = row

        if not products:
            return not_found(
                "未找到要对比的商品：" + "、".join(missing), as_of=_fixture_now()
            )

        # 价格库存（可能缺失 —— 缺失不影响对比主体）
        price_stock: dict[str, dict[str, Any]] = {}
        for row in self._data.get("price_stock", []):
            pid = row.get("product_id")
            if pid in products:
                price_stock[pid] = row

        items: list[dict[str, Any]] = []
        for pid in unique_ids:
            row = products.get(pid)
            if row is None:
                continue
            ps = price_stock.get(pid, {})
            items.append({
                "product_id": pid,
                "name": row.get("name", ""),
                "category": row.get("category", ""),
                "brand": row.get("brand", ""),
                "price": float(ps.get("price", row.get("price", 0)) or 0),
                "original_price": (
                    float(ps["original_price"])
                    if ps.get("original_price") is not None
                    else None
                ),
                "stock": int(ps.get("stock", 0) or 0),
                "in_stock": int(ps.get("stock", 0) or 0) > 0,
                "summary": row.get("summary", ""),
                "specs": dict(row.get("specs", {})),
                "features": list(row.get("features", [])),
                "compatible_models": list(row.get("compatible_models", [])),
            })

        # -- 维度表：规格 key 的并集 ----------------------------------------
        dimension_keys: list[str] = []
        for item in items:
            for key in item["specs"]:
                if key not in dimension_keys:
                    dimension_keys.append(key)

        dimensions: list[dict[str, Any]] = []
        for key in dimension_keys:
            values = [item["specs"].get(key) for item in items]
            dimensions.append({
                "dimension": key,
                "values": values,
                "comparable": False,  # 规格值多为文本，默认不可比
            })

        # -- highlights：只对可客观比较的维度下结论 ------------------------
        highlights: dict[str, str] = {}
        if len(items) >= 2:
            self._highlight_price(items, highlights)
            self._highlight_stock(items, highlights)
            self._highlight_numeric_spec(items, dimensions, highlights)

        comparison = ProductComparison(
            items=items,
            dimensions=dimensions,
            highlights=highlights,
            missing=missing,
        )
        return ok(comparison.to_dict(), as_of=_fixture_now())

    @staticmethod
    def _highlight_price(items: list[dict[str, Any]], highlights: dict[str, str]) -> None:
        """价格：谁最便宜。"""
        priced = [it for it in items if it.get("price")]
        if len(priced) < 2:
            return
        cheapest = min(priced, key=lambda it: it["price"])
        dearest = max(priced, key=lambda it: it["price"])
        if cheapest["price"] == dearest["price"]:
            highlights["价格"] = "各商品价格相同"
        else:
            gap = round(dearest["price"] - cheapest["price"], 2)
            highlights["价格"] = (
                f"{cheapest['name']} 最便宜（{cheapest['price']}），"
                f"比 {dearest['name']}（{dearest['price']}）低 {gap}"
            )

    @staticmethod
    def _highlight_stock(items: list[dict[str, Any]], highlights: dict[str, str]) -> None:
        """库存：谁有现货、谁最紧张。"""
        in_stock = [it for it in items if it.get("in_stock")]
        out = [it for it in items if not it.get("in_stock")]
        if out:
            names = "、".join(it["name"] for it in out)
            highlights["库存"] = f"{names} 目前无货"
            if in_stock:
                highlights["库存"] += f"；{'、'.join(it['name'] for it in in_stock)} 有现货"
        elif len(items) >= 2:
            scarcest = min(items, key=lambda it: it.get("stock", 0))
            highlights["库存"] = f"均有现货，{scarcest['name']} 库存最少（{scarcest.get('stock', 0)} 件）"

    @staticmethod
    def _highlight_numeric_spec(
        items: list[dict[str, Any]],
        dimensions: list[dict[str, Any]],
        highlights: dict[str, str],
    ) -> None:
        """规格里的数值维度：谁更优。

        只有能**解析出数字**且数值越大越好的规格才下结论
        （续航、亮度、功率、分辨率）。像"防水等级 IPX4"、"接口 USB-C x2"
        这种无法通用比较的，只列值不下结论。
        """
        # 越大越好的规格关键词
        bigger_better = ("续航", "亮度", "功率", "电池", "容量", "流明", "瓦", "小时")
        # 越小越好的规格关键词（数值越小越好）
        smaller_better = ("重量", "尺寸", "厚度")

        for dim in dimensions:
            name = dim["dimension"]
            numeric: list[tuple[dict[str, Any], float]] = []
            for item, value in zip(items, dim["values"]):
                if value is None:
                    continue
                parsed = _extract_number(str(value))
                if parsed is None:
                    continue
                numeric.append((item, parsed))

            if len(numeric) < 2:
                continue

            is_bigger = any(k in name for k in bigger_better)
            is_smaller = any(k in name for k in smaller_better)
            if not (is_bigger or is_smaller):
                continue

            if is_bigger:
                best = max(numeric, key=lambda pair: pair[1])
                worst = min(numeric, key=lambda pair: pair[1])
                better, worse = best, worst
                direction = "更高"
            else:
                best = min(numeric, key=lambda pair: pair[1])
                worst = max(numeric, key=lambda pair: pair[1])
                better, worse = best, worst
                direction = "更低"

            if better[1] == worse[1]:
                highlights[name] = f"各商品该指标相同（{better[0]['specs'].get(name)}）"
            else:
                highlights[name] = (
                    f"{better[0]['name']} 的「{name}」{direction}（{better[0]['specs'].get(name)}），"
                    f"{worse[0]['name']} 为 {worse[0]['specs'].get(name)}"
                )


class MockOrderAdapter(OrderPort):
    """订单（Mock）—— 含归属校验。"""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self._data = data if data is not None else load_fixtures()

    def _find(self, order_id: str, customer_id: str) -> dict[str, Any] | None:
        """查找**属于该客户**的订单。

        找不到（不存在 / 不属于该客户）一律返回 None —— 调用方无法区分，
        这正是我们要的：不能通过"是否存在"来探测他人订单。
        """
        for row in self._data.get("orders", []):
            if row.get("order_id") == order_id and row.get("customer_id") == customer_id:
                return row
        return None

    def get_order(self, order_id: str, customer_id: str) -> PortResult:
        if not order_id:
            return invalid("订单号不能为空", as_of=_fixture_now())
        row = self._find(order_id, customer_id)
        if row is None:
            # 错误文案**不嵌入订单号** —— 保证"订单不存在"与
            # "订单属于他人"两种情况的返回值**完全一致**。
            # 若两者有任何差异，攻击者就能用差异枚举出真实存在的订单号。
            return not_found("未找到该订单", as_of=_fixture_now())

        order = Order(
            order_id=row.get("order_id", ""),
            customer_id=row.get("customer_id", ""),
            status=row.get("status", ""),
            created_at=row.get("created_at", ""),
            paid_at=row.get("paid_at"),
            total_amount=float(row.get("total_amount", 0)),
            items=list(row.get("items", [])),
            receiver_name_masked=mask_name(row.get("receiver_name")),
            address_masked=mask_address(row.get("address")),
            shipping_fee=float(row.get("shipping_fee", 0)),
        )
        return ok(order.to_dict(), as_of=_fixture_now())

    def list_recent_orders(self, customer_id: str, limit: int = 5) -> PortResult:
        rows = [
            r for r in self._data.get("orders", [])
            if r.get("customer_id") == customer_id
        ]
        rows.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        items = [
            Order(
                order_id=r.get("order_id", ""),
                customer_id=r.get("customer_id", ""),
                status=r.get("status", ""),
                created_at=r.get("created_at", ""),
                paid_at=r.get("paid_at"),
                total_amount=float(r.get("total_amount", 0)),
                items=list(r.get("items", [])),
                receiver_name_masked=mask_name(r.get("receiver_name")),
                address_masked=mask_address(r.get("address")),
                shipping_fee=float(r.get("shipping_fee", 0)),
            ).to_dict()
            for r in rows[: max(1, limit)]
        ]
        return ok(items, as_of=_fixture_now())

    def get_order_status(self, order_id: str, customer_id: str) -> PortResult:
        # 归属校验：订单必须属于该客户，否则按"不存在"处理
        if self._find(order_id, customer_id) is None:
            return not_found("未找到该订单", as_of=_fixture_now())

        for row in self._data.get("order_status", []):
            if row.get("order_id") == order_id:
                status = OrderStatus(
                    order_id=order_id,
                    status=row.get("status", ""),
                    status_detail=row.get("status_detail", ""),
                    updated_at=row.get("updated_at", ""),
                    can_cancel=bool(row.get("can_cancel", False)),
                    can_refund=bool(row.get("can_refund", False)),
                )
                return ok(status.to_dict(), as_of=_fixture_now())
        return not_found("未找到该订单", as_of=_fixture_now())

    # -- 写操作（阶段 7） ----------------------------------------------------
    #
    # 三个写操作都遵守同一条规则：
    #   1. **归属校验与只读查询完全一致** —— 不属于该客户一律按"不存在"处理；
    #   2. **写之前再查一次当前状态** —— 确认凭据申请后订单状态可能变了
    #      （比如订单已经发货了，这时就不该再取消）；
    #   3. 返回**掩码后**的地址（地址是敏感信息）。
    #
    # 写操作**不改 fixtures**（fixtures 是只读的测试数据），
    # 状态变更记在 `_mutations` 里，供测试断言。

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self._data = data if data is not None else load_fixtures()
        # 写操作的变更记录（测试用）：[(action, order_id, customer_id, params)]
        self._mutations: list[dict[str, Any]] = []

    def _require_cancellable(
        self, order_id: str, customer_id: str
    ) -> tuple[dict[str, Any] | None, PortResult | None]:
        """校验订单存在、属于该客户、且当前可取消。"""
        row = self._find(order_id, customer_id)
        if row is None:
            return None, not_found("未找到该订单", as_of=_fixture_now())

        status_row = None
        for candidate in self._data.get("order_status", []):
            if candidate.get("order_id") == order_id:
                status_row = candidate
                break
        if status_row is None:
            return None, not_found("未找到该订单", as_of=_fixture_now())
        if not status_row.get("can_cancel", False):
            return None, invalid(
                "该订单当前状态不支持此操作", as_of=_fixture_now(),
            )
        return row, None

    def cancel_order(self, order_id: str, customer_id: str, reason: str = "") -> PortResult:
        row, error = self._require_cancellable(order_id, customer_id)
        if error is not None:
            return error

        self._mutations.append({
            "action": "cancel_order",
            "order_id": order_id,
            "customer_id": customer_id,
            "reason": reason,
        })
        return ok({
            "order_id": order_id,
            "action": "cancel_order",
            "status": "CANCELLED",
            "reason": reason,
            "cancelled_at": _fixture_now(),
        }, as_of=_fixture_now())

    def request_refund(self, order_id: str, customer_id: str, reason: str = "") -> PortResult:
        row = self._find(order_id, customer_id)
        if row is None:
            return not_found("未找到该订单", as_of=_fixture_now())

        status_row = None
        for candidate in self._data.get("order_status", []):
            if candidate.get("order_id") == order_id:
                status_row = candidate
                break
        if status_row is None:
            return not_found("未找到该订单", as_of=_fixture_now())
        if not status_row.get("can_refund", False):
            return invalid("该订单当前状态不支持退款", as_of=_fixture_now())

        self._mutations.append({
            "action": "request_refund",
            "order_id": order_id,
            "customer_id": customer_id,
            "reason": reason,
        })
        return ok({
            "order_id": order_id,
            "action": "request_refund",
            "status": "REFUND_PENDING",
            "reason": reason,
            "amount": float(row.get("total_amount", 0)),
            "requested_at": _fixture_now(),
        }, as_of=_fixture_now())

    def change_address(self, order_id: str, customer_id: str, address: str) -> PortResult:
        row = self._find(order_id, customer_id)
        if row is None:
            return not_found("未找到该订单", as_of=_fixture_now())
        if not (address or "").strip():
            return invalid("新收货地址不能为空", as_of=_fixture_now())

        self._mutations.append({
            "action": "change_address",
            "order_id": order_id,
            "customer_id": customer_id,
            "address": address,
        })
        return ok({
            "order_id": order_id,
            "action": "change_address",
            # 地址是敏感信息 —— 返回掩码版，不把明文回传给模型
            "address": mask_address(address),
            "changed_at": _fixture_now(),
        }, as_of=_fixture_now())


class MockLogisticsAdapter(LogisticsPort):
    """物流（Mock）—— 含归属校验。"""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self._data = data if data is not None else load_fixtures()

    def track(self, tracking_no: str, customer_id: str) -> PortResult:
        if not tracking_no:
            return invalid("运单号不能为空", as_of=_fixture_now())

        for row in self._data.get("trackings", []):
            if row.get("tracking_no") == tracking_no:
                # 归属校验：不属于该客户 -> 按"不存在"处理（文案不含运单号）
                if row.get("customer_id") != customer_id:
                    return not_found("未找到该运单", as_of=_fixture_now())
                info = {
                    "tracking_no": row.get("tracking_no", ""),
                    "order_id": row.get("order_id", ""),
                    "carrier": row.get("carrier", ""),
                    "current_status": row.get("current_status", ""),
                    "location": row.get("location"),
                    "events": list(row.get("events", [])),
                }
                return ok(info, as_of=_fixture_now())
        return not_found("未找到该运单", as_of=_fixture_now())

    def list_exceptions(self, customer_id: str, limit: int = 10) -> PortResult:
        rows = [
            r for r in self._data.get("logistics_exceptions", [])
            if r.get("customer_id") == customer_id
        ]
        rows.sort(key=lambda r: r.get("occurred_at", ""), reverse=True)
        items = [
            LogisticsException(
                tracking_no=r.get("tracking_no", ""),
                order_id=r.get("order_id", ""),
                exception_type=r.get("exception_type", ""),
                description=r.get("description", ""),
                occurred_at=r.get("occurred_at", ""),
                resolved=bool(r.get("resolved", False)),
            ).to_dict()
            for r in rows[: max(1, limit)]
        ]
        return ok(items, as_of=_fixture_now())
