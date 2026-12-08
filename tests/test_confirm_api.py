"""阶段 7：写操作确认接口测试（`POST /api/ai/manus/confirm/{token}`）。

覆盖任务书 7.4 的验收项：

- 新增接口 `POST /api/ai/manus/confirm/{token}`；
- 确认后携带凭据重新执行；
- 凭据绑定用户 —— A 不能替 B 确认；
- 过期凭据被拒；
- 参数被篡改时被拒。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.ports.audit import MemoryAuditAdapter, set_audit_adapter
from app.ports.confirmation import (
    ConfirmationService,
    set_confirmation_service,
)
from app.ports.mock_adapters import MockOrderAdapter
from app.ports.request_context import RequestContext, request_context
from app.tools.WriteOperationTools import OrderCancelTool

CANCELLABLE_ORDER = "SO2026120510002"


@pytest.fixture()
def client():
    return TestClient(app)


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


def _apply_token(
    *,
    user_id: str = "C1001",
    order_id: str = CANCELLABLE_ORDER,
    reason: str = "",
) -> str:
    """申请一张凭据（模拟写工具第一次被调用）。"""
    from app.ports.confirmation import get_confirmation_service

    cred = get_confirmation_service().request(
        user_id=user_id,
        action="order_cancel",
        target=order_id,
        params={"order_id": order_id, "reason": reason},
        params_summary=f"取消订单 {order_id}",
    )
    return cred.token


class TestConfirmEndpoint:
    def test_confirm_executes_write(self, client, _audit):
        """确认后携带凭据重新执行。"""
        token = _apply_token()

        resp = client.post(
            f"/api/ai/manus/confirm/{token}",
            json={
                "userId": "C1001",
                "params": {"order_id": CANCELLABLE_ORDER, "reason": ""},
            },
        )

        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "EXECUTED"
        assert body["action"] == "order_cancel"
        assert body["target"] == CANCELLABLE_ORDER

        # 审计里能查到这次执行
        actions = [e.get("action") for e in _audit.events]
        assert "order_cancel" in actions

    def test_confirm_by_other_user_rejected(self, client):
        """A 的凭据，B 不能确认。"""
        token = _apply_token(user_id="C1001")

        resp = client.post(
            f"/api/ai/manus/confirm/{token}",
            json={"userId": "C1002", "params": {"order_id": CANCELLABLE_ORDER}},
        )

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert detail["code"] == "CONFIRMATION_USER_MISMATCH"

    def test_unknown_token_rejected(self, client):
        resp = client.post(
            "/api/ai/manus/confirm/nonexistent-token",
            json={"userId": "C1001", "params": {}},
        )
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == "CONFIRMATION_NOT_FOUND"

    def test_tampered_params_rejected(self, client, _audit):
        """**任务书验收**：篡改参数后原确认失效。"""
        token = _apply_token(order_id=CANCELLABLE_ORDER)

        resp = client.post(
            f"/api/ai/manus/confirm/{token}",
            json={
                "userId": "C1001",
                # 订单号被换了
                "params": {"order_id": "SO2026120310003", "reason": ""},
            },
        )

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert detail["code"] in (
            "CONFIRMATION_TARGET_MISMATCH",
            "CONFIRMATION_PARAMS_MISMATCH",
        )

    def test_missing_user_id_rejected(self, client):
        """没有 userId 直接 422 —— 凭据必须绑定用户。"""
        token = _apply_token()
        resp = client.post(
            f"/api/ai/manus/confirm/{token}",
            json={"params": {"order_id": CANCELLABLE_ORDER}},
        )
        assert resp.status_code == 422

    def test_expired_token_rejected(self, client, _confirmation):
        """过期凭据被拒。"""
        import time

        token = _apply_token()
        cred = _confirmation.get(token)
        cred.expires_at = time.time() - 1

        resp = client.post(
            f"/api/ai/manus/confirm/{token}",
            json={"userId": "C1001", "params": {"order_id": CANCELLABLE_ORDER}},
        )
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == "CONFIRMATION_EXPIRED"

    def test_credential_cannot_be_reused(self, client):
        """同一张凭据不能确认两次。"""
        token = _apply_token()
        params = {"userId": "C1001", "params": {"order_id": CANCELLABLE_ORDER}}

        first = client.post(f"/api/ai/manus/confirm/{token}", json=params)
        assert first.status_code == 200

        second = client.post(f"/api/ai/manus/confirm/{token}", json=params)
        assert second.status_code == 400


class TestWriteToolIntegration:
    @pytest.mark.asyncio
    async def test_full_flow_apply_confirm_execute(self):
        """完整流程：申请 -> 确认 -> 执行。

        这是任务书 7.3/7.4 的主路径。
        """
        from app.ports.confirmation import get_confirmation_service

        tool = OrderCancelTool()
        tool.set_port(MockOrderAdapter())

        with request_context(RequestContext(user_id="C1001")):
            # ① 第一次调用：申请凭据，不执行
            first = json.loads(
                await tool._arun(order_id=CANCELLABLE_ORDER, reason="临时不需要")
            )
            assert first["data"]["status"] == "PENDING_CONFIRMATION"
            token = first["data"]["confirmation_token"]
            assert tool.port._mutations == []

            # ② 用户确认
            get_confirmation_service().confirm(token, user_id="C1001")

            # ③ 带上凭据再次调用：真正执行
            second = json.loads(
                await tool._arun(
                    order_id=CANCELLABLE_ORDER,
                    reason="临时不需要",
                    confirmation_token=token,
                )
            )

        assert second["ok"] is True
        assert second["data"]["status"] == "CANCELLED"
        assert len(tool.port._mutations) == 1
