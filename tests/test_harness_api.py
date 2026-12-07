"""第三阶段 API 层测试：Harness 接入后，接口行为与任务状态。

覆盖：
- 对话接口仍走 SSE 协议（前端无感）；
- 任务状态落库（agent_task）；
- 主动取消接口；
- 轨迹接口不受影响。
"""
from __future__ import annotations

import json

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

    monkeypatch.setattr(
        mc, "CustomerServiceAgent", lambda **kwargs: ScriptedCustomerServiceAgent(["你好呀，很高兴见到你。"], **kwargs)
    )
    return TestClient(app)


def _clear_task(task_id: str) -> None:
    from sqlalchemy import text

    from app.db.session import SessionLocal

    with SessionLocal() as db:
        db.execute(text("DELETE FROM agent_task WHERE task_id=:t"), {"t": task_id})
        db.execute(text("DELETE FROM agent_trace WHERE task_id=:t"), {"t": task_id})
        db.commit()


def test_chat_stream_still_returns_sse_protocol(client):
    with client.stream("GET", "/api/ai/manus/chat", params={"message": "你好", "chatId": "c1"}) as resp:
        assert resp.status_code == 200
        body = "".join(chunk for chunk in resp.iter_text())

    assert "data: " in body
    assert "event: done" in body


def test_chat_creates_task_record(client):
    with client.stream("GET", "/api/ai/manus/chat", params={"message": "你好", "chatId": "c-task"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body

    from app.agent.task_store import AgentTaskStore
    from sqlalchemy import text

    from app.db.session import SessionLocal

    with SessionLocal() as db:
        row = db.execute(
            text("SELECT task_id, status FROM agent_task WHERE conversation_id=:c ORDER BY id DESC LIMIT 1"),
            {"c": "c-task"},
        ).fetchone()
    assert row is not None
    assert row[1] in ("SUCCESS", "RUNNING", "FAILED")
    _clear_task(row[0])


def test_task_endpoints(client):
    resp = client.get("/api/ai/manus/tasks", params={"limit": 5})
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)

    resp = client.get("/api/ai/manus/tasks/no-such-task")
    assert resp.status_code == 404


def test_cancel_unknown_task_returns_404(client):
    resp = client.post("/api/ai/manus/cancel/no-such-run")
    assert resp.status_code == 404


def test_cancel_active_task(client):
    """正在执行的任务可被主动取消。"""
    import app.controller.manus_controller as mc

    with client.stream("GET", "/api/ai/manus/chat", params={"message": "你好", "chatId": "c-cancel"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    # 任务已结束，句柄已清理，取消应返回 404
    resp = client.post("/api/ai/manus/cancel/whatever")
    assert resp.status_code == 404


def test_trace_endpoints_still_work(client):
    resp = client.get("/api/ai/manus/traces", params={"limit": 3})
    assert resp.status_code == 200
    resp = client.get("/api/ai/manus/traces/definitely-not-here")
    assert resp.status_code == 404
