"""第五阶段：会话角色落库与审计测试。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.agent.support_agent import SupportAgent
from app.main import app
from app.tools.registry import ROLE_DEVELOPER, ROLE_MEMBER, ROLE_VISITOR
from tests.fakes import FakeLLM


class ScriptedSupportAgent(SupportAgent):
    def __init__(self, scripts, **kwargs):
        super().__init__(**kwargs)
        self.llm = FakeLLM(scripts)


@pytest.fixture()
def client(monkeypatch):
    import app.controller.manus_controller as mc

    monkeypatch.setattr(
        mc, "SupportAgent", lambda **kwargs: ScriptedSupportAgent(["你好。"], **kwargs)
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
                       params={"message": "你好", "chatId": "role-1", "role": "visitor"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert _query_role("role-1") == ROLE_VISITOR


def test_trace_records_default_role(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "role-2"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert _query_role("role-2") == ROLE_MEMBER


def test_trace_records_developer_role(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "role-3", "role": "developer"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert _query_role("role-3") == ROLE_DEVELOPER


def test_trace_json_contains_session_role():
    agent = SupportAgent(role=ROLE_VISITOR)
    assert agent.trace.session_role == ROLE_VISITOR
    assert agent.trace.to_dict()["session_role"] == ROLE_VISITOR
