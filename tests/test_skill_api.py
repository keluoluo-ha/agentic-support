"""S4 API 层验证：Skill 选择结果体现在轨迹与任务状态里。

阶段 10.1：接口要求 `Authorization: Bearer <token>`。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.agent.customer_service_agent import CustomerServiceAgent
from app.main import app
from tests.conftest import auth_header, register_token
from tests.fakes import FakeLLM

# 阶段 10.1：接口要求 Bearer 凭证
AUTH = auth_header(register_token("u_skill"))


class ScriptedCustomerServiceAgent(CustomerServiceAgent):
    def __init__(self, scripts, **kwargs):
        super().__init__(**kwargs)
        self.llm = FakeLLM(scripts)
        # Skill 选择器用 Mock LLM，避免真实付费调用
        from app.skills.loader import SkillLoader
        from app.skills.registry import get_customer_service_registry
        from app.skills.selector import SkillSelector

        registry = get_customer_service_registry(refresh=True)
        self.attach_skills(
            SkillSelector(registry, default_skill="customer_service", llm=None),
            SkillLoader(registry),
        )


@pytest.fixture()
def client(monkeypatch):
    import app.controller.manus_controller as mc

    monkeypatch.setattr(
        mc, "CustomerServiceAgent", lambda **kwargs: ScriptedCustomerServiceAgent(["好的，我在这儿。"], **kwargs)
    )
    return TestClient(app)


def test_chat_records_skill_in_trace(client):
    from sqlalchemy import text

    from app.db.session import SessionLocal

    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "我要转人工客服", "chatId": "c-skill"},
                       headers=AUTH) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body

    with SessionLocal() as db:
        row = db.execute(
            text("SELECT task_id, skill_names FROM agent_trace WHERE conversation_id=:c "
                 "ORDER BY id DESC LIMIT 1"),
            {"c": "c-skill"},
        ).fetchone()
    assert row is not None
    assert row[1] == "customer_service"


def test_chat_still_works_for_unknown_intent(client):
    """无规则命中时走降级，主链路仍正常。"""
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "zzzz qqqq", "chatId": "c-fallback"},
                       headers=AUTH) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert "data: " in body


def test_chat_without_token_returns_401(client):
    """阶段 10.1 验收：无有效凭证的请求返回 401。"""
    resp = client.get("/api/ai/manus/chat", params={"message": "你好"})
    assert resp.status_code == 401
