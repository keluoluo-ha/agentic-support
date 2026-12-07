"""第五阶段：会话角色落库与审计测试。

2026-12 改造：角色 visitor/member/developer -> customer/agent/admin。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.agent.customer_service_agent import CustomerServiceAgent
from app.main import app
from app.tools.registry import ROLE_ADMIN, ROLE_AGENT, ROLE_CUSTOMER
from tests.fakes import FakeLLM


class ScriptedCustomerServiceAgent(CustomerServiceAgent):
    def __init__(self, scripts, **kwargs):
        super().__init__(**kwargs)
        self.llm = FakeLLM(scripts)


@pytest.fixture()
def client(monkeypatch):
    import app.controller.manus_controller as mc

    monkeypatch.setattr(
        mc, "CustomerServiceAgent", lambda **kwargs: ScriptedCustomerServiceAgent(["你好。"], **kwargs)
    )
    return TestClient(app)


def _query_role(conversation_id: str) -> str | None:
    from app.db.session import SessionLocal

    with SessionLocal() as db:
        row = db.execute(
            text("SELECT session_role FROM agent_trace WHERE conversation_id=:c "
                 "ORDER BY id DESC LIMIT 1"),
            {"c": conversation_id},
        ).fetchone()
    return row[0] if row else None


def test_trace_records_session_role(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "role-1", "role": "customer"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert _query_role("role-1") == ROLE_CUSTOMER


def test_trace_records_default_role(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "role-2"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert _query_role("role-2") == ROLE_CUSTOMER


def test_trace_records_agent_role(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "role-3", "role": "agent"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert _query_role("role-3") == ROLE_AGENT


def test_trace_records_admin_role(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "role-4", "role": "admin"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert _query_role("role-4") == ROLE_ADMIN


def test_trace_json_contains_session_role():
    agent = CustomerServiceAgent(role=ROLE_CUSTOMER)
    assert agent.trace.session_role == ROLE_CUSTOMER
    assert agent.trace.to_dict()["session_role"] == ROLE_CUSTOMER
