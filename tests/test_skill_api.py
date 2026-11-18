"""S4 API 层验证：Skill 选择结果体现在轨迹与任务状态里。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.agent.support_agent import SupportAgent
from app.main import app
from tests.fakes import FakeLLM


class ScriptedSupportAgent(SupportAgent):
    def __init__(self, scripts, **kwargs):
        super().__init__(**kwargs)
        self.llm = FakeLLM(scripts)
        # Skill 选择器用 Mock LLM，避免真实付费调用
        from app.skills.loader import SkillLoader
        from app.skills.registry import get_registry
        from app.skills.selector import SkillSelector

        registry = get_registry(refresh=True)
        self.attach_skills(
            SkillSelector(registry, default_skill="emotional_support", llm=None),
            SkillLoader(registry),
        )


@pytest.fixture()
def client(monkeypatch):
    import app.controller.manus_controller as mc

    monkeypatch.setattr(
        mc, "SupportAgent", lambda **kwargs: ScriptedSupportAgent(["好的，我在这儿。"], **kwargs)
    )
    return TestClient(app)


def test_chat_records_skill_in_trace(client):
    from sqlalchemy import text

    from app.db.session import SessionLocal

    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "我最近很焦虑，压力好大", "chatId": "c-skill"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body

    with SessionLocal() as db:
        row = db.execute(
            text("SELECT task_id, skill_names FROM agent_trace WHERE conversation_id=:c "
                 "ORDER BY id DESC LIMIT 1"),
            {"c": "c-skill"},
        ).fetchone()
    assert row is not None
    assert row[1] == "emotional_support"


def test_chat_still_works_for_unknown_intent(client):
    """无规则命中时走降级，主链路仍正常。"""
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "zzzz qqqq", "chatId": "c-fallback"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert "data: " in body
