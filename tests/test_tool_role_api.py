"""第五阶段 API 层验证：角色权限透传到 Agent。

2026-12 改造：角色 visitor/member/developer -> customer/agent/admin，
terminal 工具彻底移除。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.agent.customer_service_agent import CustomerServiceAgent
from app.controller.manus_controller import normalize_role
from app.main import app
from app.tools.registry import ROLE_ADMIN, ROLE_AGENT, ROLE_CUSTOMER
from tests.fakes import FakeLLM

CAPTURED: dict[str, object] = {}


class ScriptedCustomerServiceAgent(CustomerServiceAgent):
    def __init__(self, role=ROLE_CUSTOMER):
        super().__init__(role=role)
        self.llm = FakeLLM(["好的。"])
        CAPTURED["role"] = role
        CAPTURED["visible"] = {p["name"] for p in self.available_tools.to_params()}


@pytest.fixture()
def client(monkeypatch):
    import app.controller.manus_controller as mc

    monkeypatch.setattr(mc, "CustomerServiceAgent", lambda role=ROLE_CUSTOMER: ScriptedCustomerServiceAgent(role))
    return TestClient(app)


def test_normalize_role():
    assert normalize_role(None) == ROLE_CUSTOMER
    assert normalize_role("") == ROLE_CUSTOMER
    assert normalize_role("customer") == ROLE_CUSTOMER
    assert normalize_role("AGENT") == ROLE_AGENT
    # 非法值降级为 customer，不放大权限
    assert normalize_role("root") == ROLE_CUSTOMER
    assert normalize_role("developer") == ROLE_CUSTOMER
    assert normalize_role("admin ") == ROLE_ADMIN


def test_chat_default_role_is_customer(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c1"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert CAPTURED["role"] == ROLE_CUSTOMER
    assert "file_operation" not in CAPTURED["visible"]
    assert "web_search" in CAPTURED["visible"]


def test_chat_agent_role_has_write_tools(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c2", "role": "agent"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert CAPTURED["role"] == ROLE_AGENT
    assert "file_operation" in CAPTURED["visible"]


def test_chat_never_exposes_terminal(client):
    """terminal 工具已移除：即使传 admin 也拿不到。"""
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c3", "role": "admin"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert "terminal" not in CAPTURED["visible"]


def test_chat_invalid_role_falls_back_to_customer(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c4", "role": "superuser"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert CAPTURED["role"] == ROLE_CUSTOMER
