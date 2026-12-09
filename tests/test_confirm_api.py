"""阶段 7 + 阶段 10.1：写操作确认接口测试（`POST /api/ai/manus/confirm/{token}`）。

覆盖任务书 7.4 的验收项：

- 新增接口 `POST /api/ai/manus/confirm/{token}`；
- 确认后携带凭据重新执行；
- 凭据绑定用户 —— A 不能替 B 确认；
- 过期凭据被拒；
- 参数被篡改时被拒。

阶段 10.1 的变化
----------------
**用户身份不再来自请求 body**，而来自 `Authorization` 头。

这修掉了一个真实的越权口子：原来 body 里传的 `userId` 是客户端自报的，
而 `ConfirmationService.consume()` 的"绑定本人"校验拿它比对 ——
没有鉴权的前提下，任何人都能拿别人的 token 来确认写操作。

现在 body 里不再有 `userId`，身份只认 token。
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
from tests.conftest import FIXTURE_CUSTOMER_ID, TEST_TOKEN_AGENT, register_token

CANCELLABLE_ORDER = "SO2026120510002"

# 阶段 10.1：身份只认 token。
#
# 写操作的归属校验要求 token 的 user_id == fixture 里订单的 customer_id，
# 所以这里给 fixture 客户 C1001 注册一个专属 token。
CUSTOMER_TOKEN = register_token(FIXTURE_CUSTOMER_ID)
CUSTOMER_USER_ID = FIXTURE_CUSTOMER_ID
# agent token 对应 `u_agent` —— 用来测"别的用户不能确认"
OTHER_USER_ID = "u_agent"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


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
    user_id: str = CUSTOMER_USER_ID,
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
            json={"params": {"order_id": CANCELLABLE_ORDER, "reason": ""}},
            headers=_auth(CUSTOMER_TOKEN),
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
        """A 的凭据，B 不能确认。

        阶段 10.1 之后，这层校验终于有意义了 ——
        之前 body 里的 userId 是客户端自报的，B 可以随便填成 A。
        """
        token = _apply_token(user_id=CUSTOMER_USER_ID)

        resp = client.post(
            f"/api/ai/manus/confirm/{token}",
            json={"params": {"order_id": CANCELLABLE_ORDER}},
            headers=_auth(TEST_TOKEN_AGENT),
        )

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert detail["code"] == "CONFIRMATION_USER_MISMATCH"

    def test_unknown_token_rejected(self, client):
        resp = client.post(
            "/api/ai/manus/confirm/nonexistent-token",
            json={"params": {}},
            headers=_auth(CUSTOMER_TOKEN),
        )
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == "CONFIRMATION_NOT_FOUND"

    def test_tampered_params_rejected(self, client, _audit):
        """**任务书验收**：篡改参数后原确认失效。"""
        token = _apply_token(order_id=CANCELLABLE_ORDER)

        resp = client.post(
            f"/api/ai/manus/confirm/{token}",
            json={
                # 订单号被换了
                "params": {"order_id": "SO2026120310003", "reason": ""},
            },
            headers=_auth(CUSTOMER_TOKEN),
        )

        assert resp.status_code == 400
        detail = resp.json()["detail"]
        assert detail["code"] in (
            "CONFIRMATION_TARGET_MISMATCH",
            "CONFIRMATION_PARAMS_MISMATCH",
        )

    def test_confirm_without_token_returns_401(self, client):
        """阶段 10.1 验收：无有效凭证的请求返回 401。"""
        token = _apply_token()
        resp = client.post(
            f"/api/ai/manus/confirm/{token}",
            json={"params": {"order_id": CANCELLABLE_ORDER}},
        )
        assert resp.status_code == 401

    def test_expired_token_rejected(self, client, _confirmation):
        """过期凭据被拒。"""
        import time

        token = _apply_token()
        cred = _confirmation.get(token)
        cred.expires_at = time.time() - 1

        resp = client.post(
            f"/api/ai/manus/confirm/{token}",
            json={"params": {"order_id": CANCELLABLE_ORDER}},
            headers=_auth(CUSTOMER_TOKEN),
        )
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == "CONFIRMATION_EXPIRED"

    def test_credential_cannot_be_reused(self, client):
        """同一张凭据不能确认两次。"""
        token = _apply_token()
        params = {"params": {"order_id": CANCELLABLE_ORDER}}

        first = client.post(
            f"/api/ai/manus/confirm/{token}", json=params, headers=_auth(CUSTOMER_TOKEN)
        )
        assert first.status_code == 200

        second = client.post(
            f"/api/ai/manus/confirm/{token}", json=params, headers=_auth(CUSTOMER_TOKEN)
        )
        assert second.status_code == 400

    def test_confirm_is_audited(self, client, _audit):
        """阶段 10.x：确认动作本身要有审计记录。

        执行审计回答"做了什么"，确认审计回答"谁点的确认" ——
        少了后者，写操作的合法性来源在审计链里就断了。
        """
        token = _apply_token()
        client.post(
            f"/api/ai/manus/confirm/{token}",
            json={"params": {"order_id": CANCELLABLE_ORDER}},
            headers=_auth(CUSTOMER_TOKEN),
        )
        tools = [e.get("tool_name") for e in _audit.events]
        assert "confirm_action" in tools
        # 确认审计必须带上凭据 ID
        confirm_events = [
            e for e in _audit.events if e.get("tool_name") == "confirm_action"
        ]
        assert confirm_events[0].get("confirmation_token") == token
        assert confirm_events[0].get("user_id") == CUSTOMER_USER_ID


class TestWriteToolIntegration:
    @pytest.mark.asyncio
    async def test_full_flow_apply_confirm_execute(self):
        """完整流程：申请 -> 确认 -> 执行。

        这是任务书 7.3/7.4 的主路径。
        """
        from app.ports.confirmation import get_confirmation_service

        tool = OrderCancelTool()
        tool.set_port(MockOrderAdapter())

        with request_context(RequestContext(user_id=CUSTOMER_USER_ID)):
            # ① 第一次调用：申请凭据，不执行
            first = json.loads(
                await tool._arun(order_id=CANCELLABLE_ORDER, reason="临时不需要")
            )
            assert first["data"]["status"] == "PENDING_CONFIRMATION"
            token = first["data"]["confirmation_token"]
            assert tool.port._mutations == []

            # ② 用户确认
            get_confirmation_service().confirm(token, user_id=CUSTOMER_USER_ID)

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
