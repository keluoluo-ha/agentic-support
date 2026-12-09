"""S2 冒烟：启动 FastAPI，用 TestClient 验证 SSE 协议与轨迹接口。

不调用真实模型：用 monkeypatch 替换 CustomerServiceAgent 的 LLM，避免付费调用。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.agent.customer_service_agent import CustomerServiceAgent
from app.main import app
from tests.conftest import TEST_TOKEN_CUSTOMER
from tests.fakes import FakeLLM

# 阶段 10.1：接口要求 Bearer 凭证
AUTH_HEADER = {"Authorization": f"Bearer {TEST_TOKEN_CUSTOMER}"}


class ScriptedCustomerServiceAgent(CustomerServiceAgent):
    """用 FakeLLM 替换真实模型的 CustomerServiceAgent。"""

    def __init__(self, scripts, **kwargs):
        super().__init__(**kwargs)
        self.llm = FakeLLM(scripts)


@pytest.fixture()
def client(monkeypatch):
    import app.controller.manus_controller as mc

    monkeypatch.setattr(
        mc, "CustomerServiceAgent", lambda **kwargs: ScriptedCustomerServiceAgent(["你好呀，很高兴见到你。"], **kwargs)
    )
    return TestClient(app)


def test_chat_stream_returns_text_and_done(client):
    with client.stream(
        "GET", "/api/ai/manus/chat",
        params={"message": "你好", "chatId": "c1"},
        headers=AUTH_HEADER,
    ) as resp:
        assert resp.status_code == 200
        body = "".join(chunk for chunk in resp.iter_text())

    assert "data: " in body
    assert "event: done" in body
    assert "status" in body


def test_chat_stream_persists_trace(client):
    with client.stream(
        "GET", "/api/ai/manus/chat",
        params={"message": "你好", "chatId": "c-trace"},
        headers=AUTH_HEADER,
    ) as resp:
        body = "".join(chunk for chunk in resp.iter_text())

    assert "event: done" in body
    # 轨迹应已落库
    from app.agent.trace_store import AgentTraceStore
    from sqlalchemy import select

    from app.agent.trace_store import AgentTraceRecord
    from app.db.session import SessionLocal

    with SessionLocal() as db:
        row = db.scalars(
            select(AgentTraceRecord).where(AgentTraceRecord.conversation_id == "c-trace")
        ).first()
    assert row is not None
    assert row.total_tokens > 0
    loaded = AgentTraceStore.load(row.task_id)
    assert loaded is not None


def test_trace_list_endpoint(client):
    resp = client.get("/api/ai/manus/traces", params={"limit": 5}, headers=AUTH_HEADER)
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)


def test_trace_detail_404_for_unknown(client):
    resp = client.get("/api/ai/manus/traces/nope-not-exist", headers=AUTH_HEADER)
    assert resp.status_code == 404
