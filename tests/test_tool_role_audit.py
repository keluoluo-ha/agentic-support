"""第五阶段：会话角色落库与审计测试。

2026-12 改造：角色 visitor/member/developer -> customer/agent/admin。

2026-12 阶段 10.1 鉴权接入：**落库的角色来自 token**，
不再是"请求参数被忽略后一律 customer"。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.agent.customer_service_agent import CustomerServiceAgent
from app.main import app
from app.tools.registry import ROLE_ADMIN, ROLE_AGENT, ROLE_CUSTOMER
from tests.conftest import TEST_TOKEN_ADMIN, TEST_TOKEN_AGENT, TEST_TOKEN_CUSTOMER
from tests.fakes import FakeLLM


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class ScriptedCustomerServiceAgent(CustomerServiceAgent):
    def __init__(self, scripts, **kwargs):
        super().__init__(**kwargs)
        self.llm = FakeLLM(scripts)


@pytest.fixture()
def client(monkeypatch):
    """阶段 2：Agent 由 AgentRunner 构造，注入点从 controller 移到 runner。"""
    from app.agent.runner import get_agent_runner

    runner = get_agent_runner()
    monkeypatch.setattr(
        runner,
        "_agent_factory",
        lambda: ScriptedCustomerServiceAgent(["你好。"], role=ROLE_CUSTOMER),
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
                       params={"message": "你好", "chatId": "role-1"},
                       headers=_auth(TEST_TOKEN_CUSTOMER)) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert _query_role("role-1") == ROLE_CUSTOMER


def test_trace_records_default_role(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "role-2"},
                       headers=_auth(TEST_TOKEN_CUSTOMER)) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert _query_role("role-2") == ROLE_CUSTOMER


def test_trace_records_customer_even_when_param_says_agent(client):
    """阶段 10.1：请求参数 role=agent 不再生效，落库的是 token 的角色。

    与阶段 2 的区别：阶段 2 是"参数被忽略，一律 customer"；
    阶段 10.1 是"参数被忽略，取 token 的角色"。
    """
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "role-3", "role": "agent"},
                       headers=_auth(TEST_TOKEN_CUSTOMER)) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert _query_role("role-3") == ROLE_CUSTOMER


def test_trace_records_admin_role_forced_to_customer(client):
    """请求参数 role=admin 不再生效（customer token 依然是 customer）。"""
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "role-4", "role": "admin"},
                       headers=_auth(TEST_TOKEN_CUSTOMER)) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert _query_role("role-4") == ROLE_CUSTOMER


def test_trace_json_contains_session_role():
    agent = CustomerServiceAgent(role=ROLE_CUSTOMER)
    assert agent.trace.session_role == ROLE_CUSTOMER
    assert agent.trace.to_dict()["session_role"] == ROLE_CUSTOMER


def test_internal_agent_records_its_real_role():
    """进程内构造的 Agent 仍如实记录自己的角色（审计不能撒谎）。"""
    agent = CustomerServiceAgent(role=ROLE_ADMIN)
    assert agent.trace.session_role == ROLE_ADMIN
    assert agent.trace.to_dict()["session_role"] == ROLE_ADMIN
