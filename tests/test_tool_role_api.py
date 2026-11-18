"""第五阶段 API 层验证：角色权限透传到 Agent。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.agent.support_agent import SupportAgent
from app.controller.manus_controller import normalize_role
from app.main import app
from app.tools.registry import ROLE_DEVELOPER, ROLE_MEMBER, ROLE_VISITOR
from tests.fakes import FakeLLM

CAPTURED: dict[str, object] = {}


class ScriptedSupportAgent(SupportAgent):
    def __init__(self, role=ROLE_MEMBER):
        super().__init__(role=role)
        self.llm = FakeLLM(["好的。"])
        CAPTURED["role"] = role
        CAPTURED["visible"] = {p["name"] for p in self.available_tools.to_params()}


@pytest.fixture()
def client(monkeypatch):
    import app.controller.manus_controller as mc

    monkeypatch.setattr(mc, "SupportAgent", lambda role=ROLE_MEMBER: ScriptedSupportAgent(role))
    return TestClient(app)


def test_normalize_role():
    assert normalize_role(None) == ROLE_MEMBER
    assert normalize_role("") == ROLE_MEMBER
    assert normalize_role("visitor") == ROLE_VISITOR
    assert normalize_role("DEVELOPER") == ROLE_DEVELOPER
    # 非法值降级为 member，不放大权限
    assert normalize_role("root") == ROLE_MEMBER
    assert normalize_role("admin") == ROLE_MEMBER
    assert normalize_role("developer ") == ROLE_DEVELOPER


def test_chat_default_role_is_member(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c1"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert CAPTURED["role"] == ROLE_MEMBER
    assert "file_operation" in CAPTURED["visible"]
    assert "terminal" not in CAPTURED["visible"]


def test_chat_visitor_role_hides_write_tools(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c2", "role": "visitor"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert CAPTURED["role"] == ROLE_VISITOR
    assert "file_operation" not in CAPTURED["visible"]
    assert "terminal" not in CAPTURED["visible"]
    assert "web_search" in CAPTURED["visible"]


def test_chat_developer_role_has_terminal(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c3", "role": "developer"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert CAPTURED["role"] == ROLE_DEVELOPER
    assert "terminal" in CAPTURED["visible"]


def test_chat_invalid_role_falls_back_to_member(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c4", "role": "superuser"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert CAPTURED["role"] == ROLE_MEMBER
