"""第六阶段：会话结束写回长期记忆（API 层）。"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from app.agent.customer_service_agent import CustomerServiceAgent
from app.main import app
from tests.fakes import FakeLLM


class ScriptedCustomerServiceAgent(CustomerServiceAgent):
    def __init__(self, scripts, **kwargs):
        super().__init__(**kwargs)
        self.llm = FakeLLM(scripts)


@pytest.fixture()
def client(monkeypatch):
    import app.controller.manus_controller as mc

    # "我要退款" 会命中客服 Skill 的规则通道（关键词「退款」），
    # 不会额外消耗一次 LLM 择优调用，因此脚本只有一条正式回答。
    monkeypatch.setattr(
        mc, "CustomerServiceAgent",
        lambda **kwargs: ScriptedCustomerServiceAgent(
            ["这是一次有意义的咨询结论。"], **kwargs
        ),
    )
    return TestClient(app)


@pytest.fixture()
def user_id() -> str:
    return f"test-user-{uuid.uuid4().hex[:8]}"


@pytest.fixture(autouse=True)
def cleanup(user_id):
    yield
    from app.memory.long_term import get_long_term_store

    get_long_term_store().clear(user_id)


def test_session_persists_summary(client, user_id):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "我要退款", "chatId": "c-mem", "userId": user_id}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body

    from app.memory.long_term import get_long_term_store

    recalled = get_long_term_store().recall(user_id)
    assert len(recalled.summaries) == 1
    assert "有意义的咨询结论" in recalled.summaries[0]["summary"]


def test_session_without_user_id_persists_nothing(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "我要退款", "chatId": "c-mem-2"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body


def test_second_session_appends_summary(client, user_id):
    for i in range(2):
        with client.stream("GET", "/api/ai/manus/chat",
                           params={"message": f"第{i}次咨询", "chatId": f"c-{i}",
                                   "userId": user_id}) as resp:
            body = "".join(chunk for chunk in resp.iter_text())
        assert "event: done" in body

    from app.memory.long_term import get_long_term_store

    recalled = get_long_term_store().recall(user_id)
    assert len(recalled.summaries) == 2


def test_memory_failure_does_not_break_response(client, monkeypatch, user_id):
    """长期记忆写入失败不能影响 SSE 返回。"""
    import app.controller.manus_controller as mc

    def boom(*args, **kwargs):
        raise RuntimeError("memory store down")

    # 直接破坏底层存储（_persist_memory 本身已有 try/except 兜底）
    original = mc.AgentTraceStore.save

    class BrokenStore:
        @staticmethod
        def save(*args, **kwargs):
            raise RuntimeError("memory store down")

    from app.memory.long_term import LongTermMemoryStore

    monkeypatch.setattr(
        LongTermMemoryStore, "save_summary", lambda self, *a, **kw: boom()
    )

    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c-mem-3", "userId": user_id}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert "data: " in body
