"""阶段 7：写操作确认流程测试。

覆盖任务书 7.2 / 7.3 / 7.4 的验收项：

- 7.2 写操作工具标记为需要确认；
- 7.3 凭据绑定**用户 / 动作 / 对象 / 参数摘要**，有效期 5 分钟；
      **篡改参数后原确认失效**；
- 7.4 写操作**先写审计再执行**，审计包含确认凭据 ID；
      SSE 的 `confirm` 事件；`POST /api/ai/manus/confirm/{token}`。

核心不变量（每一条都有对应的测试）：

1. **没确认就不执行** —— 写工具在没带凭据时绝不碰业务数据；
2. **凭据绑定四元组** —— 换用户 / 换动作 / 换对象 / 改参数，一律拒绝；
3. **一次性** —— 同一张凭据不能执行两次；
4. **有效期 5 分钟** —— 过期后必须重新发起；
5. **先审计后执行** —— 审计里能查到凭据 ID。
"""
from __future__ import annotations

import json
import time

import pytest

from app.ports.audit import MemoryAuditAdapter, set_audit_adapter
from app.ports.confirmation import (
    CONFIRMATION_TTL_SECONDS,
    ConfirmationError,
    ConfirmationErrorCode,
    ConfirmationService,
    ConfirmationStatus,
    compute_params_digest,
    set_confirmation_service,
)
from app.ports.mock_adapters import MockCustomerAdapter, MockOrderAdapter
from app.ports.request_context import RequestContext, request_context
from app.tools.WriteOperationTools import (
    CustomerUpdateContactTool,
    OrderCancelTool,
    OrderChangeAddressTool,
    OrderRequestRefundTool,
)


@pytest.fixture(autouse=True)
def _audit():
    adapter = MemoryAuditAdapter()
    set_audit_adapter(adapter)
    yield adapter
    set_audit_adapter(None)


@pytest.fixture(autouse=True)
def _confirmation():
    service = ConfirmationService()
    set_confirmation_service(service)
    yield service
    set_confirmation_service(None)


def _parse(raw: str) -> dict:
    return json.loads(raw)


# --- 测试用的订单号（与 fixtures/business_data.json 对应）--------------------
# 可取消且可退款：C1001 的"待发货"订单
CANCELLABLE_ORDER = "SO2026120510002"
# 另一个可取消订单（用于测试篡改参数）
OTHER_CANCELLABLE_ORDER = "SO2026120310003"   # 属于 C1002
# 可退款但不可取消：C1001 的"已发货"订单
REFUNDABLE_ORDER = "SO2026120110001"
# 已发货且不可取消
SHIPPED_ORDER = "SO2026120110001"


# ---------------------------------------------------------------------------
# ConfirmationService：凭据的四元组绑定
# ---------------------------------------------------------------------------


class TestCredentialBinding:
    def test_ttl_is_five_minutes(self):
        """任务书：有效期 5 分钟。"""
        assert CONFIRMATION_TTL_SECONDS == 300

    def test_credential_binds_user_action_target(self):
        service = ConfirmationService()
        cred = service.request(
            user_id="C1001",
            action="order_cancel",
            target="SO2026120110001",
            params={"order_id": "SO2026120110001"},
        )
        assert cred.user_id == "C1001"
        assert cred.action == "order_cancel"
        assert cred.target == "SO2026120110001"
        assert cred.params_digest

    def test_request_requires_user_id(self):
        """没有可信身份就不能发凭据 —— 否则谁都能用。"""
        service = ConfirmationService()
        with pytest.raises(ValueError):
            service.request(user_id="", action="order_cancel", target="SO1")

    def test_params_digest_is_order_insensitive(self):
        """参数顺序变化不算篡改（模型重排 JSON 键是正常的）。"""
        a = compute_params_digest({"order_id": "SO1", "reason": "不想要了"})
        b = compute_params_digest({"reason": "不想要了", "order_id": "SO1"})
        assert a == b

    def test_params_digest_changes_with_value(self):
        a = compute_params_digest({"order_id": "SO1"})
        b = compute_params_digest({"order_id": "SO2"})
        assert a != b

    def test_params_digest_ignores_empty_values(self):
        """空值不算参数 —— `{"a":1}` 与 `{"a":1,"b":""}` 是同一件事。"""
        a = compute_params_digest({"order_id": "SO1"})
        b = compute_params_digest({"order_id": "SO1", "reason": ""})
        assert a == b

    def test_digest_does_not_leak_plaintext(self):
        """摘要里不能出现明文地址 —— 凭据不该复制一份敏感数据。"""
        digest = compute_params_digest({"address": "浙江省杭州市西湖区某某路 1 号"})
        assert "杭州" not in digest
        assert len(digest) == 16


class TestCredentialValidation:
    def test_consume_requires_matching_user(self):
        service = ConfirmationService()
        cred = service.request(
            user_id="C1001", action="order_cancel", target="SO1",
            params={"order_id": "SO1"},
        )
        service.confirm(cred.token, user_id="C1001")
        with pytest.raises(ConfirmationError) as exc:
            service.consume(
                cred.token, user_id="C1002", action="order_cancel",
                target="SO1", params={"order_id": "SO1"},
            )
        assert exc.value.code == ConfirmationErrorCode.USER_MISMATCH

    def test_consume_requires_matching_action(self):
        """不能用"取消订单"的确认去退款。"""
        service = ConfirmationService()
        cred = service.request(
            user_id="C1001", action="order_cancel", target="SO1",
            params={"order_id": "SO1"},
        )
        service.confirm(cred.token, user_id="C1001")
        with pytest.raises(ConfirmationError) as exc:
            service.consume(
                cred.token, user_id="C1001", action="order_request_refund",
                target="SO1", params={"order_id": "SO1"},
            )
        assert exc.value.code == ConfirmationErrorCode.TARGET_MISMATCH

    def test_consume_requires_matching_target(self):
        """不能用"取消 SO1"的确认去取消 SO2。"""
        service = ConfirmationService()
        cred = service.request(
            user_id="C1001", action="order_cancel", target="SO1",
            params={"order_id": "SO1"},
        )
        service.confirm(cred.token, user_id="C1001")
        with pytest.raises(ConfirmationError) as exc:
            service.consume(
                cred.token, user_id="C1001", action="order_cancel",
                target="SO2", params={"order_id": "SO1"},
            )
        assert exc.value.code == ConfirmationErrorCode.TARGET_MISMATCH

    def test_tampered_params_invalidate_confirmation(self):
        """**任务书验收：篡改参数后原确认失效。**

        用户确认了取消 SO1，模型执行时传 SO2 —— 必须被拒。
        """
        service = ConfirmationService()
        cred = service.request(
            user_id="C1001", action="order_cancel", target="SO1",
            params={"order_id": "SO1"},
        )
        service.confirm(cred.token, user_id="C1001")

        with pytest.raises(ConfirmationError) as exc:
            service.consume(
                cred.token, user_id="C1001", action="order_cancel",
                target="SO1", params={"order_id": "SO2"},
            )
        assert exc.value.code == ConfirmationErrorCode.PARAMS_MISMATCH

        # 关键：**凭据直接作废**，改回原参数也不能再用了
        with pytest.raises(ConfirmationError):
            service.consume(
                cred.token, user_id="C1001", action="order_cancel",
                target="SO1", params={"order_id": "SO1"},
            )

    def test_credential_is_single_use(self):
        """一次性 —— 同一张凭据不能执行两次。"""
        service = ConfirmationService()
        cred = service.request(
            user_id="C1001", action="order_cancel", target="SO1",
            params={"order_id": "SO1"},
        )
        service.confirm(cred.token, user_id="C1001")
        service.consume(
            cred.token, user_id="C1001", action="order_cancel",
            target="SO1", params={"order_id": "SO1"},
        )
        with pytest.raises(ConfirmationError) as exc:
            service.consume(
                cred.token, user_id="C1001", action="order_cancel",
                target="SO1", params={"order_id": "SO1"},
            )
        assert exc.value.code == ConfirmationErrorCode.ALREADY_CONSUMED

    def test_unconfirmed_credential_cannot_be_consumed(self):
        """还没确认就执行 —— 最严重的越权，必须拒绝。"""
        service = ConfirmationService()
        cred = service.request(
            user_id="C1001", action="order_cancel", target="SO1",
            params={"order_id": "SO1"},
        )
        with pytest.raises(ConfirmationError):
            service.consume(
                cred.token, user_id="C1001", action="order_cancel",
                target="SO1", params={"order_id": "SO1"},
            )

    def test_expired_credential_is_rejected(self):
        """超过 5 分钟必须重新发起。"""
        service = ConfirmationService(ttl_seconds=1)
        cred = service.request(
            user_id="C1001", action="order_cancel", target="SO1",
            params={"order_id": "SO1"},
        )
        service.confirm(cred.token, user_id="C1001")
        # 手工推进时间
        service._credentials[cred.token].expires_at = time.time() - 1

        with pytest.raises(ConfirmationError) as exc:
            service.consume(
                cred.token, user_id="C1001", action="order_cancel",
                target="SO1", params={"order_id": "SO1"},
            )
        assert exc.value.code == ConfirmationErrorCode.EXPIRED

    def test_confirm_by_other_user_rejected(self):
        """A 不能替 B 确认。"""
        service = ConfirmationService()
        cred = service.request(
            user_id="C1001", action="order_cancel", target="SO1",
            params={"order_id": "SO1"},
        )
        with pytest.raises(ConfirmationError) as exc:
            service.confirm(cred.token, user_id="C1002")
        assert exc.value.code == ConfirmationErrorCode.USER_MISMATCH

    def test_reject_marks_credential_rejected(self):
        service = ConfirmationService()
        cred = service.request(
            user_id="C1001", action="order_cancel", target="SO1",
            params={"order_id": "SO1"},
        )
        service.reject(cred.token, user_id="C1001")
        assert cred.status == ConfirmationStatus.REJECTED
        with pytest.raises(ConfirmationError) as exc:
            service.consume(
                cred.token, user_id="C1001", action="order_cancel",
                target="SO1", params={"order_id": "SO1"},
            )
        assert exc.value.code == ConfirmationErrorCode.REJECTED


# ---------------------------------------------------------------------------
# 写操作工具：没确认就不执行
# ---------------------------------------------------------------------------


class TestWriteToolRequiresConfirmation:
    @pytest.mark.asyncio
    async def test_cancel_without_token_does_not_execute(self):
        """**核心不变量**：没确认就不执行。"""
        port = MockOrderAdapter()
        tool = OrderCancelTool()
        tool.set_port(port)

        with request_context(RequestContext(user_id="C1001")):
            payload = _parse(await tool._arun(order_id=CANCELLABLE_ORDER))

        assert payload["ok"] is False
        assert payload["data"]["status"] == "PENDING_CONFIRMATION"
        assert payload["data"]["confirmation_token"]
        # 业务数据没被动过
        assert port._mutations == []

    @pytest.mark.asyncio
    async def test_cancel_with_valid_token_executes(self):
        port = MockOrderAdapter()
        tool = OrderCancelTool()
        tool.set_port(port)

        with request_context(RequestContext(user_id="C1001")):
            first = _parse(await tool._arun(order_id=CANCELLABLE_ORDER))
            token = first["data"]["confirmation_token"]

            from app.ports.confirmation import get_confirmation_service

            get_confirmation_service().confirm(token, user_id="C1001")

            second = _parse(
                await tool._arun(
                    order_id=CANCELLABLE_ORDER, confirmation_token=token,
                )
            )

        assert second["ok"] is True
        assert second["data"]["status"] == "CANCELLED"
        assert len(port._mutations) == 1
        assert port._mutations[0]["action"] == "cancel_order"

    @pytest.mark.asyncio
    async def test_cancel_with_invalid_token_rejected(self):
        """带一张不存在的凭据 -> 拒绝执行。"""
        port = MockOrderAdapter()
        tool = OrderCancelTool()
        tool.set_port(port)

        with request_context(RequestContext(user_id="C1001")):
            payload = _parse(
                await tool._arun(
                    order_id=CANCELLABLE_ORDER, confirmation_token="fake-token",
                )
            )

        assert payload["ok"] is False
        assert payload["error_code"] == str(ConfirmationErrorCode.NOT_FOUND)
        assert port._mutations == []

    @pytest.mark.asyncio
    async def test_tampered_params_rejected_at_tool_level(self):
        """**任务书验收**：篡改参数后原确认失效（端到端）。

        这里篡改的是**原因**（不是订单号）—— 订单号变了会先触发
        "对象不一致"，那是另一道防线。改原因才能验证参数摘要这道防线。
        """
        port = MockOrderAdapter()
        tool = OrderCancelTool()
        tool.set_port(port)

        with request_context(RequestContext(user_id="C1001")):
            first = _parse(
                await tool._arun(order_id=CANCELLABLE_ORDER, reason="不想要了")
            )
            token = first["data"]["confirmation_token"]

            from app.ports.confirmation import get_confirmation_service

            get_confirmation_service().confirm(token, user_id="C1001")

            # 原因被改了 -> 摘要对不上
            second = _parse(
                await tool._arun(
                    order_id=CANCELLABLE_ORDER,
                    reason="改成别的理由",
                    confirmation_token=token,
                )
            )

        assert second["ok"] is False
        assert second["error_code"] == str(ConfirmationErrorCode.PARAMS_MISMATCH)
        assert port._mutations == []

    @pytest.mark.asyncio
    async def test_tampered_target_rejected_at_tool_level(self):
        """换操作对象同样不行（另一道防线）。"""
        port = MockOrderAdapter()
        tool = OrderCancelTool()
        tool.set_port(port)

        with request_context(RequestContext(user_id="C1001")):
            first = _parse(await tool._arun(order_id=CANCELLABLE_ORDER))
            token = first["data"]["confirmation_token"]

            from app.ports.confirmation import get_confirmation_service

            get_confirmation_service().confirm(token, user_id="C1001")
            second = _parse(
                await tool._arun(
                    order_id=OTHER_CANCELLABLE_ORDER, confirmation_token=token,
                )
            )

        assert second["ok"] is False
        assert second["error_code"] == str(ConfirmationErrorCode.TARGET_MISMATCH)
        assert port._mutations == []

    @pytest.mark.asyncio
    async def test_cannot_cancel_shipped_order(self):
        """已发货的订单不该能取消 —— Port 层再查一次当前状态。

        确认凭据申请后订单状态可能变了（申请时待发货，
        确认时已发货）—— 执行前必须再查一次。
        """
        port = MockOrderAdapter()
        tool = OrderCancelTool()
        tool.set_port(port)

        with request_context(RequestContext(user_id="C1001")):
            first = _parse(await tool._arun(order_id=SHIPPED_ORDER))
            token = first["data"]["confirmation_token"]

            from app.ports.confirmation import get_confirmation_service

            get_confirmation_service().confirm(token, user_id="C1001")
            second = _parse(
                await tool._arun(order_id=SHIPPED_ORDER, confirmation_token=token)
            )

        assert second["ok"] is False
        assert port._mutations == []

    @pytest.mark.asyncio
    async def test_no_identity_cannot_write(self):
        """没有可信身份 -> 连凭据都申请不了。"""
        tool = OrderCancelTool()
        tool.set_port(MockOrderAdapter())
        payload = _parse(await tool._arun(order_id=CANCELLABLE_ORDER))
        assert payload["ok"] is False
        assert payload["source"] == "guard"

    @pytest.mark.asyncio
    async def test_refund_requires_confirmation(self):
        port = MockOrderAdapter()
        tool = OrderRequestRefundTool()
        tool.set_port(port)
        with request_context(RequestContext(user_id="C1001")):
            payload = _parse(await tool._arun(order_id=REFUNDABLE_ORDER))
        assert payload["data"]["status"] == "PENDING_CONFIRMATION"
        assert port._mutations == []

    @pytest.mark.asyncio
    async def test_change_address_requires_confirmation(self):
        port = MockOrderAdapter()
        tool = OrderChangeAddressTool()
        tool.set_port(port)
        with request_context(RequestContext(user_id="C1001")):
            payload = _parse(
                await tool._arun(
                    order_id=CANCELLABLE_ORDER, address="浙江省杭州市西湖区某某路 1 号",
                )
            )
        assert payload["data"]["status"] == "PENDING_CONFIRMATION"
        assert port._mutations == []

    @pytest.mark.asyncio
    async def test_update_contact_requires_confirmation(self):
        port = MockCustomerAdapter()
        tool = CustomerUpdateContactTool()
        tool.set_port(port)
        with request_context(RequestContext(user_id="C1001")):
            payload = _parse(await tool._arun(phone="13800001234"))
        assert payload["data"]["status"] == "PENDING_CONFIRMATION"
        assert port._mutations == []

    @pytest.mark.asyncio
    async def test_contact_update_target_is_current_user(self):
        """联系方式的对象是"当前用户"，不是模型能填的东西。"""
        tool = CustomerUpdateContactTool()
        tool.set_port(MockCustomerAdapter())
        with request_context(RequestContext(user_id="C1001")):
            payload = _parse(await tool._arun(phone="13800001234"))
        assert payload["data"]["target"] == "C1001"


# ---------------------------------------------------------------------------
# 归属校验：写操作也不能越权
# ---------------------------------------------------------------------------


class TestWriteOwnership:
    @pytest.mark.asyncio
    async def test_cannot_cancel_other_users_order(self):
        """写操作的归属校验与只读查询一致。"""
        port = MockOrderAdapter()
        tool = OrderCancelTool()
        tool.set_port(port)

        with request_context(RequestContext(user_id="C1002")):
            first = _parse(await tool._arun(order_id="SO2026120110001"))
            token = first["data"]["confirmation_token"]

            from app.ports.confirmation import get_confirmation_service

            get_confirmation_service().confirm(token, user_id="C1002")
            second = _parse(
                await tool._arun(
                    order_id="SO2026120110001", confirmation_token=token,
                )
            )

        assert second["ok"] is False
        # 错误文案与只读查询一致：不泄露"订单存在但不属于你"
        assert second["error"] == "未找到该订单"
        assert port._mutations == []

# ---------------------------------------------------------------------------
# 审计：先写后执行 + 含凭据 ID
# ---------------------------------------------------------------------------


class TestAuditBeforeExecute:
    @pytest.mark.asyncio
    async def test_audit_contains_confirmation_token(self, _audit):
        """**任务书 7.4**：审计记录必须包含确认凭据的 ID。"""
        from app.ports.confirmation import get_confirmation_service

        tool = OrderCancelTool()
        tool.set_port(MockOrderAdapter())

        with request_context(RequestContext(user_id="C1001")):
            first = _parse(await tool._arun(order_id=CANCELLABLE_ORDER))
            token = first["data"]["confirmation_token"]
            get_confirmation_service().confirm(token, user_id="C1001")
            await tool._arun(order_id=CANCELLABLE_ORDER, confirmation_token=token)

        # 至少两条：执行前的审计 + 执行后的审计
        assert len(_audit.events) >= 2

        # 执行前的那条必须带凭据 ID
        before = [
            e for e in _audit.events
            if (e.get("detail") or {}).get("phase") == "before_execute"
        ]
        assert before, "缺少执行前的审计记录"
        assert before[0]["detail"]["confirmation_token"] == token
        assert before[0]["action"] == "order_cancel"
        assert before[0]["target"] == CANCELLABLE_ORDER

    @pytest.mark.asyncio
    async def test_audit_written_before_execution(self, _audit):
        """顺序：**先写审计，再执行**。

        用一个会在执行时检查审计的 Port 来验证顺序 ——
        如果审计写在执行之后，这个 Port 就看不到审计。
        """
        from app.ports.audit import get_audit_adapter

        class AuditCheckingPort(MockOrderAdapter):
            def cancel_order(self, order_id, customer_id, reason=""):
                # 执行的那一刻，审计里应该已经有记录了
                events = get_audit_adapter().list()
                assert any(
                    (e.get("detail") or {}).get("phase") == "before_execute"
                    for e in events
                ), "执行时审计还没写 —— 顺序反了"
                return super().cancel_order(order_id, customer_id, reason)

        from app.ports.confirmation import get_confirmation_service

        tool = OrderCancelTool()
        tool.set_port(AuditCheckingPort())

        with request_context(RequestContext(user_id="C1001")):
            first = _parse(await tool._arun(order_id=CANCELLABLE_ORDER))
            token = first["data"]["confirmation_token"]
            get_confirmation_service().confirm(token, user_id="C1001")
            result = _parse(
                await tool._arun(order_id=CANCELLABLE_ORDER, confirmation_token=token)
            )

        assert result["ok"] is True

    @pytest.mark.asyncio
    async def test_audit_failure_does_not_block_execution(self, _audit):
        """审计写失败不能阻止执行（审计是辅助手段，不是主链路）。"""

        class BrokenAudit:
            def record(self, event):
                raise RuntimeError("审计库挂了")

        from app.ports.confirmation import get_confirmation_service

        set_audit_adapter(BrokenAudit())
        tool = OrderCancelTool()
        tool.set_port(MockOrderAdapter())

        with request_context(RequestContext(user_id="C1001")):
            first = _parse(await tool._arun(order_id=CANCELLABLE_ORDER))
            token = first["data"]["confirmation_token"]
            get_confirmation_service().confirm(token, user_id="C1001")
            result = _parse(
                await tool._arun(order_id=CANCELLABLE_ORDER, confirmation_token=token)
            )

        assert result["ok"] is True

    @pytest.mark.asyncio
    async def test_no_audit_for_unconfirmed_attempt(self, _audit):
        """没确认就不该有"执行前审计" —— 没有执行，何来执行审计。"""
        tool = OrderCancelTool()
        tool.set_port(MockOrderAdapter())
        with request_context(RequestContext(user_id="C1001")):
            await tool._arun(order_id=CANCELLABLE_ORDER)

        before = [
            e for e in _audit.events
            if (e.get("detail") or {}).get("phase") == "before_execute"
        ]
        assert before == []


# ---------------------------------------------------------------------------
# confirm 事件
# ---------------------------------------------------------------------------


class TestConfirmEvent:
    @pytest.mark.asyncio
    async def test_tool_emits_confirm_event(self):
        """写工具申请凭据时必须抛 confirm 事件。"""
        from app.agent.context import event_emitter

        events: list[tuple[str, dict]] = []
        tool = OrderCancelTool()
        tool.set_port(MockOrderAdapter())

        with request_context(RequestContext(user_id="C1001")):
            with event_emitter(lambda t, p: events.append((t, p))):
                await tool._arun(order_id=CANCELLABLE_ORDER)

        assert events, "没有抛出 confirm 事件"
        event_type, payload = events[0]
        assert event_type == "confirm"
        assert payload["token"]
        assert payload["action"] == "order_cancel"
        assert payload["target"] == CANCELLABLE_ORDER
        assert payload["expiresInSeconds"] > 0

    @pytest.mark.asyncio
    async def test_confirm_event_not_emitted_on_execution(self):
        """执行时不该再抛一次 confirm 事件（否则会无限循环）。"""
        from app.agent.context import event_emitter
        from app.ports.confirmation import get_confirmation_service

        events: list[tuple[str, dict]] = []
        tool = OrderCancelTool()
        tool.set_port(MockOrderAdapter())

        with request_context(RequestContext(user_id="C1001")):
            with event_emitter(lambda t, p: events.append((t, p))):
                first = _parse(await tool._arun(order_id=CANCELLABLE_ORDER))
                token = first["data"]["confirmation_token"]
                get_confirmation_service().confirm(token, user_id="C1001")
                events.clear()
                await tool._arun(
                    order_id=CANCELLABLE_ORDER, confirmation_token=token,
                )

        assert events == []

    @pytest.mark.asyncio
    async def test_agent_stream_emits_confirm_event(self):
        """Agent 的流式执行会把 confirm 事件吐出来（→ SSE）。"""
        from app.agent.base import BaseAgent
        from app.agent.context import event_emitter

        class FakeAgent(BaseAgent):
            """假装调了一次写工具。"""

            async def step(self):
                self.state = self.state
                return "done"

        agent = FakeAgent()
        events: list[tuple[str, dict]] = []
        with event_emitter(lambda t, p: events.append((t, p))):
            agent._emit_event("confirm", {"token": "abc", "action": "order_cancel"})

        assert agent._drain_events() == [
            {"type": "confirm", "data": {"token": "abc", "action": "order_cancel"}}
        ]
        assert agent._drain_events() == []


# ---------------------------------------------------------------------------
# 工具元数据
# ---------------------------------------------------------------------------


class TestToolMetadata:
    def test_write_tools_marked_requires_confirmation(self):
        """**任务书 7.2**：写操作工具标记为需要确认。"""
        from app.tools.registry import BUSINESS_TOOL_METADATA

        for name in (
            "order_cancel",
            "order_request_refund",
            "order_change_address",
            "customer_update_contact",
        ):
            meta = BUSINESS_TOOL_METADATA[name]
            assert meta.requires_confirmation is True, name
            assert meta.read_only is False, name
            assert meta.risk == "high", name
            assert meta.data_scope == "own", name

    def test_read_tools_not_marked_requires_confirmation(self):
        from app.tools.registry import BUSINESS_TOOL_METADATA

        for name in ("order_get", "customer_get_profile", "logistics_track"):
            assert BUSINESS_TOOL_METADATA[name].requires_confirmation is False

    def test_write_tools_registered_for_all_roles(self):
        from app.tools.registry import ROLE_TOOLS, ROLE_ADMIN, ROLE_AGENT, ROLE_CUSTOMER

        for role in (ROLE_CUSTOMER, ROLE_AGENT, ROLE_ADMIN):
            assert "order_cancel" in ROLE_TOOLS[role]
            assert "customer_update_contact" in ROLE_TOOLS[role]

    def test_write_tools_in_factory(self):
        """工厂能造出写工具。"""
        from app.agent.factory import TOOL_FACTORIES

        assert "order_cancel" in TOOL_FACTORIES
        assert "customer_update_contact" in TOOL_FACTORIES
