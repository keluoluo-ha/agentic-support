"""阶段 4：业务工具与 Port 层测试。

覆盖：
- 每个业务工具都有基于 Mock Port 的单元测试（任务书验收项）；
- 归属校验：查他人订单/运单返回权限错误且**不泄露存在性**；
- 掩码：手机号/地址/姓名脱敏；
- 统一返回格式 {ok, data, as_of, source, error}；
- RequestContext 注入：customer_id 不进入模型可见参数。
"""
from __future__ import annotations

import json

import pytest

from app.ports.audit import MemoryAuditAdapter, set_audit_adapter
from app.ports.mock_adapters import (
    MockCustomerAdapter,
    MockLogisticsAdapter,
    MockOrderAdapter,
    MockProductAdapter,
    mask_address,
    mask_email,
    mask_name,
    mask_phone,
)
from app.ports.request_context import (
    RequestContext,
    get_request_context,
    request_context,
    resolve_context,
)
from app.tools.CustomerTools import (
    CustomerGetMembershipTool,
    CustomerGetProfileTool,
    CustomerListServiceHistoryTool,
)
from app.tools.LogisticsTools import (
    LogisticsListExceptionsTool,
    LogisticsTrackTool,
)
from app.tools.OrderTools import (
    OrderGetStatusTool,
    OrderGetTool,
    OrderListRecentTool,
)
from app.tools.ProductTools import (
    ProductGetDetailTool,
    ProductGetPriceStockTool,
    ProductSearchTool,
)
from app.tools.tool_collection import ToolCollection


@pytest.fixture(autouse=True)
def _audit():
    """审计用内存适配器，避免测试写库。"""
    adapter = MemoryAuditAdapter()
    set_audit_adapter(adapter)
    yield adapter
    set_audit_adapter(None)


def _parse(raw: str) -> dict:
    return json.loads(raw)


# ---------------------------------------------------------------------------
# 掩码
# ---------------------------------------------------------------------------


class TestMasking:
    def test_phone(self):
        assert mask_phone("13800138000") == "138****8000"
        assert mask_phone(None) is None
        assert mask_phone("123") == "***"

    def test_email(self):
        assert mask_email("zhangwei@example.com") == "zh***i@example.com"
        assert mask_email(None) is None
        assert mask_email("invalid") is None

    def test_name(self):
        assert mask_name("张伟") == "张*"
        assert mask_name("李") == "李"
        assert mask_name(None) is None

    def test_address(self):
        assert mask_address("北京市海淀区中关村大街1号") == "北京市海淀区****"
        assert mask_address("上海市浦东新区世纪大道100号") == "上海市浦东新区****"
        assert mask_address(None) is None

    def test_address_idempotent(self):
        """已打码的地址再打一次不变（不能变成 ****）。"""
        once = mask_address("北京市海淀区中关村大街1号")
        assert mask_address(once) == once


# ---------------------------------------------------------------------------
# Port 层：归属校验
# ---------------------------------------------------------------------------


class TestOrderPortOwnership:
    def test_own_order_found(self):
        result = MockOrderAdapter().get_order("SO2026120110001", "C1001")
        assert result.ok is True
        assert result.data["order_id"] == "SO2026120110001"

    def test_other_customers_order_returns_not_found(self):
        """越权查他人订单 -> "未找到"，不是"无权限"。

        关键：不能泄露该订单是否存在。
        """
        result = MockOrderAdapter().get_order("SO2026120310003", "C1001")
        assert result.ok is False
        assert result.error_code == "NOT_FOUND"
        # 错误文案不含订单号 —— 否则可用于探测订单存在性
        assert "SO2026120310003" not in result.error

    def test_nonexistent_order_same_error(self):
        """不存在的订单与他人订单返回**完全相同**的错误。

        这是防探测的关键：两者若有差异，攻击者就能用返回值差异
        枚举出哪些订单号真实存在。
        """
        adapter = MockOrderAdapter()
        others = adapter.get_order("SO2026120310003", "C1001")
        missing = adapter.get_order("SO9999999999", "C1001")
        assert others.error == missing.error
        assert others.error_code == missing.error_code

    def test_status_also_checks_ownership(self):
        adapter = MockOrderAdapter()
        assert adapter.get_order_status("SO2026120110001", "C1001").ok is True
        assert adapter.get_order_status("SO2026120110001", "C1002").ok is False

    def test_list_recent_only_own(self):
        result = MockOrderAdapter().list_recent_orders("C1001", 10)
        assert result.ok is True
        assert all(item["customer_id"] == "C1001" for item in result.data)
        assert len(result.data) == 3


class TestLogisticsPortOwnership:
    def test_own_tracking(self):
        result = MockLogisticsAdapter().track("YT2026120212345", "C1001")
        assert result.ok is True
        assert result.data["carrier"] == "顺丰速运"

    def test_other_tracking_returns_not_found(self):
        result = MockLogisticsAdapter().track("YT2026120212345", "C1002")
        assert result.ok is False
        assert result.error_code == "NOT_FOUND"

    def test_exceptions_only_own(self):
        result = MockLogisticsAdapter().list_exceptions("C1001")
        assert result.ok is True
        assert len(result.data) == 1


# ---------------------------------------------------------------------------
# Port 层：数据
# ---------------------------------------------------------------------------


class TestCustomerPort:
    def test_profile_masked(self):
        result = MockCustomerAdapter().get_customer("C1001")
        assert result.ok is True
        assert result.data["phone"] == "138****8000"
        assert "@example.com" in result.data["email"]
        assert "13800138000" not in json.dumps(result.data, ensure_ascii=False)

    def test_profile_not_found(self):
        assert MockCustomerAdapter().get_customer("C9999").ok is False

    def test_membership(self):
        result = MockCustomerAdapter().get_membership("C1001")
        assert result.ok is True
        assert result.data["level"] == "黄金会员"
        assert result.data["discount_rate"] == 0.95

    def test_service_history_sorted_desc(self):
        result = MockCustomerAdapter().list_service_history("C1001")
        assert result.ok is True
        created = [item["created_at"] for item in result.data]
        assert created == sorted(created, reverse=True)

    def test_service_history_limit(self):
        result = MockCustomerAdapter().list_service_history("C1001", 1)
        assert len(result.data) == 1


class TestProductPort:
    def test_search(self):
        result = MockProductAdapter().search_products("耳机")
        assert result.ok is True
        assert len(result.data) == 2
        assert all("耳机" in item["name"] for item in result.data)

    def test_search_empty_keyword(self):
        result = MockProductAdapter().search_products("")
        assert result.ok is False
        assert result.error_code == "INVALID"

    def test_search_no_match(self):
        result = MockProductAdapter().search_products("不存在的商品")
        assert result.ok is True
        assert result.data == []

    def test_detail(self):
        result = MockProductAdapter().get_product_detail("P-A1001")
        assert result.ok is True
        assert result.data["specs"]["降噪深度"] == "-42dB"
        assert result.data["compatible_models"]

    def test_detail_not_found(self):
        assert MockProductAdapter().get_product_detail("P-XXX").ok is False

    def test_price_stock_in_stock(self):
        result = MockProductAdapter().get_price_stock("P-A1001")
        assert result.ok is True
        assert result.data["in_stock"] is True
        assert result.data["stock"] == 42

    def test_price_stock_out_of_stock(self):
        result = MockProductAdapter().get_price_stock("P-C3001")
        assert result.data["in_stock"] is False
        assert result.data["stock"] == 0

    def test_price_stock_has_as_of(self):
        result = MockProductAdapter().get_price_stock("P-A1001")
        assert result.as_of is not None
        assert result.data["updated_at"]


# ---------------------------------------------------------------------------
# 工具层：统一返回格式
# ---------------------------------------------------------------------------


class TestUnifiedFormat:
    @pytest.mark.asyncio
    async def test_success_shape(self):
        tool = CustomerGetMembershipTool()
        tool.set_port(MockCustomerAdapter())
        with request_context(RequestContext(user_id="C1001")):
            payload = _parse(await tool._arun())

        assert set(payload.keys()) == {"ok", "data", "as_of", "source", "error"}
        assert payload["ok"] is True
        assert payload["data"]["level"] == "黄金会员"
        assert payload["error"] is None
        assert payload["as_of"] is not None

    @pytest.mark.asyncio
    async def test_not_found_is_not_an_exception(self):
        """查不到是**正常业务结果**，不是异常。

        抛异常会让模型以为工具坏了从而反复重试。
        """
        tool = OrderGetTool()
        tool.set_port(MockOrderAdapter())
        with request_context(RequestContext(user_id="C1001")):
            payload = _parse(await tool._arun(order_id="SO9999999999"))
        assert payload["ok"] is False
        assert payload["error"]

    @pytest.mark.asyncio
    async def test_port_exception_becomes_error_payload(self):
        """Port 崩了也要返回统一格式，不能把异常抛给模型。"""

        class BrokenPort:
            def get_customer(self, customer_id):
                raise RuntimeError("数据库连不上")

        tool = CustomerGetProfileTool()
        tool.set_port(BrokenPort())
        with request_context(RequestContext(user_id="C1001")):
            payload = _parse(await tool._arun())

        assert payload["ok"] is False
        assert "暂时不可用" in payload["error"]
        # 不能把内部异常细节暴露给模型
        assert "Traceback" not in payload["error"]


# ---------------------------------------------------------------------------
# 工具层：RequestContext 注入
# ---------------------------------------------------------------------------


class TestRequestContextInjection:
    @pytest.mark.asyncio
    async def test_customer_id_not_in_model_params(self):
        """**关键**：customer_id 绝不能出现在模型可见的参数里。

        否则模型可以自己填 customer_id，用户一句"查 C1002 的订单"
        就可能越权。
        """
        for tool in (
            OrderGetTool(), OrderListRecentTool(), OrderGetStatusTool(),
            CustomerGetProfileTool(), CustomerGetMembershipTool(),
            CustomerListServiceHistoryTool(),
            LogisticsTrackTool(), LogisticsListExceptionsTool(),
        ):
            schema = tool.args_schema.model_json_schema()
            props = schema.get("properties", {})
            assert "customer_id" not in props, f"{tool.name} 暴露了 customer_id"
            assert "user_id" not in props, f"{tool.name} 暴露了 user_id"

    @pytest.mark.asyncio
    async def test_no_context_returns_unauthorized(self):
        tool = OrderGetTool()
        tool.set_port(MockOrderAdapter())
        payload = _parse(await tool._arun(order_id="SO2026120110001"))
        assert payload["ok"] is False
        assert payload["source"] == "guard"

    @pytest.mark.asyncio
    async def test_context_user_id_is_used(self):
        """上下文里的 user_id 决定归属，不是模型参数。"""
        tool = OrderGetTool()
        tool.set_port(MockOrderAdapter())
        with request_context(RequestContext(user_id="C1002")):
            # C1002 查自己的单 -> 有数据
            own = _parse(await tool._arun(order_id="SO2026120310003"))
            # C1002 查 C1001 的单 -> 未找到
            other = _parse(await tool._arun(order_id="SO2026120110001"))

        assert own["ok"] is True
        assert other["ok"] is False

    @pytest.mark.asyncio
    async def test_product_tools_need_no_identity(self):
        """商品是公开数据，不需要登录。"""
        tool = ProductSearchTool()
        tool.set_port(MockProductAdapter())
        payload = _parse(await tool._arun(keyword="耳机"))
        assert payload["ok"] is True


# ---------------------------------------------------------------------------
# RequestContext 本身
# ---------------------------------------------------------------------------


class TestRequestContext:
    def test_contextvar_set_and_get(self):
        assert get_request_context() is None
        ctx = RequestContext(user_id="C1001", role="customer")
        with request_context(ctx):
            assert get_request_context() is ctx
        assert get_request_context() is None

    def test_resolve_falls_back_to_agent_context(self):
        from app.agent.context import execution_context

        with execution_context(task_id="T1", user_id="C1001"):
            ctx = resolve_context()
            assert ctx.user_id == "C1001"
            assert ctx.task_id == "T1"

    def test_resolve_explicit_wins(self):
        from app.agent.context import execution_context

        with execution_context(task_id="T1", user_id="C1001"):
            ctx = resolve_context(user_id="C9999")
            assert ctx.user_id == "C9999"

    def test_is_anonymous(self):
        assert RequestContext().is_anonymous is True
        assert RequestContext(user_id="C1").is_anonymous is False


# ---------------------------------------------------------------------------
# 审计
# ---------------------------------------------------------------------------


class TestAudit:
    @pytest.mark.asyncio
    async def test_audit_recorded_with_context(self, _audit):
        tool = OrderGetTool()
        tool.set_port(MockOrderAdapter())
        with request_context(
            RequestContext(user_id="C1001", task_id="T9", role="customer")
        ):
            await tool._arun(order_id="SO2026120110001")

        assert _audit.events
        event = _audit.events[-1]
        assert event["tool_name"] == "order_get"
        assert event["user_id"] == "C1001"
        assert event["task_id"] == "T9"
        assert event["ok"] is True

    @pytest.mark.asyncio
    async def test_audit_failure_does_not_break_tool(self, _audit):
        """审计写失败不能影响工具返回。"""

        class BrokenAudit:
            def record(self, event):
                raise RuntimeError("审计库挂了")

        set_audit_adapter(BrokenAudit())
        tool = CustomerGetMembershipTool()
        tool.set_port(MockCustomerAdapter())
        with request_context(RequestContext(user_id="C1001")):
            payload = _parse(await tool._arun())
        assert payload["ok"] is True


# ---------------------------------------------------------------------------
# 工具集合：上下文注入 + 护栏
# ---------------------------------------------------------------------------


class TestToolCollectionIntegration:
    @pytest.mark.asyncio
    async def test_collection_injects_context(self):
        tools = ToolCollection(OrderGetTool(), role="customer")
        tools.set_request_context(RequestContext(user_id="C1001"))
        raw = await tools.execute("order_get", {"order_id": "SO2026120110001"})
        payload = _parse(raw)
        assert payload["ok"] is True

    @pytest.mark.asyncio
    async def test_guard_blocked_prevents_tool_execution(self):
        """护栏拦截后，工具执行侧也要拦（模型可能不理会系统消息）。"""
        from app.agent.exceptions import ToolPermissionError

        tools = ToolCollection(OrderGetTool(), role="customer")
        tools.set_request_context(RequestContext(user_id="C1001"))
        tools.guard_blocked = True

        with pytest.raises(ToolPermissionError):
            await tools.execute("order_get", {"order_id": "SO2026120110001"})
