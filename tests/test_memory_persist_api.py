"""第六阶段：会话结束写回长期记忆（API 层）。

阶段 2：Agent 改由 AgentRunner 构造，注入点从 controller 移到 runner。

阶段 10.1：用户 ID 来自 token（不再是 `?userId=` 参数）。
每个用例注册一个独立 token，保证记忆按用户隔离、互不污染。
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from app.agent.customer_service_agent import CustomerServiceAgent
from app.main import app
from app.tools.registry import ROLE_CUSTOMER
from tests.conftest import auth_header, register_token
from tests.fakes import FakeLLM


class ScriptedCustomerServiceAgent(CustomerServiceAgent):
    def __init__(self, scripts, **kwargs):
        super().__init__(**kwargs)
        self.llm = FakeLLM(scripts)


@pytest.fixture()
def client(monkeypatch):
    """阶段 2：Agent 由 AgentRunner 构造，注入点从 controller 移到 runner。"""
    from app.agent.runner import get_agent_runner

    runner = get_agent_runner()
    # "我要退款" 会命中客服 Skill 的规则通道（关键词「退款」），
    # 不会额外消耗一次 LLM 择优调用，因此脚本只有一条正式回答。
    monkeypatch.setattr(
        runner,
        "_agent_factory",
        lambda: ScriptedCustomerServiceAgent(
            ["这是一次有意义的咨询结论。"], role=ROLE_CUSTOMER
        ),
    )
    return TestClient(app)


@pytest.fixture()
def user_id() -> str:
    return f"test-user-{uuid.uuid4().hex[:8]}"


@pytest.fixture()
def token(user_id: str) -> str:
    """为该用例的用户注册一个静态 token。"""
    return register_token(user_id)


@pytest.fixture(autouse=True)
def cleanup(user_id):
    yield
    from app.memory.long_term import get_long_term_store

    get_long_term_store().clear(user_id)


def test_session_persists_summary(client, user_id, token):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "我要退款", "chatId": "c-mem"},
                       headers=auth_header(token)) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body

    from app.memory.long_term import get_long_term_store

    recalled = get_long_term_store().recall(user_id)
    assert len(recalled.summaries) == 1
    assert "有意义的咨询结论" in recalled.summaries[0]["summary"]


def test_session_without_user_id_persists_nothing(client):
    """阶段 10.1：无凭证 -> 401，什么都不该发生。"""
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "我要退款", "chatId": "c-mem-2"}) as resp:
        assert resp.status_code == 401
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" not in body


def test_second_session_appends_summary(client, user_id, token):
    for i in range(2):
        with client.stream("GET", "/api/ai/manus/chat",
                           params={"message": f"第{i}次咨询", "chatId": f"c-{i}"},
                           headers=auth_header(token)) as resp:
            body = "".join(chunk for chunk in resp.iter_text())
        assert "event: done" in body

    from app.memory.long_term import get_long_term_store

    recalled = get_long_term_store().recall(user_id)
    assert len(recalled.summaries) == 2


def test_memory_failure_does_not_break_response(client, monkeypatch, user_id, token):
    """长期记忆写入失败不能影响 SSE 返回。"""
    from app.memory.long_term import LongTermMemoryStore

    def boom(*args, **kwargs):
        raise RuntimeError("memory store down")

    monkeypatch.setattr(
        LongTermMemoryStore, "save_summary", lambda self, *a, **kw: boom()
    )

    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c-mem-3"},
                       headers=auth_header(token)) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert "data: " in body
