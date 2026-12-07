"""API 层验证：角色权限。

2026-12 客服化改造：角色 visitor/member/developer -> customer/agent/admin，
terminal 工具彻底移除。

2026-12 阶段 2 安全修复：**HTTP 请求参数 `role` 不再被信任**。
鉴权接入前，所有外部请求一律按最低权限（customer）执行。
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
    """把 Runner 的 Agent 工厂换成脚本化 Agent。

    阶段 2 起 controller 不再直接构造 Agent（改由 AgentRunner 统一入口负责），
    所以这里要注入 factory 而不是 monkeypatch controller 里的类引用。
    """
    from app.agent.runner import get_agent_runner

    runner = get_agent_runner()
    monkeypatch.setattr(
        runner,
        "_agent_factory",
        lambda: ScriptedCustomerServiceAgent(ROLE_CUSTOMER),
    )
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


def test_chat_role_parameter_is_ignored(client):
    """阶段 2 安全修复：请求参数里的 role=agent 拿不到写工具。

    改造前客户端可以自行声明角色（?role=agent 直接拿到 file_operation），
    这等于没有权限控制。鉴权接入前一律按最低权限执行。
    """
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c2", "role": "agent"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    # 角色被强制降为 customer，写工具不可见
    assert CAPTURED["role"] == ROLE_CUSTOMER
    assert "file_operation" not in CAPTURED["visible"]


def test_chat_never_exposes_terminal(client):
    """terminal 工具已移除：即使传 admin 也拿不到。"""
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c3", "role": "admin"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert "terminal" not in CAPTURED["visible"]
    # 且 admin 角色本身也被忽略
    assert CAPTURED["role"] == ROLE_CUSTOMER


def test_chat_invalid_role_falls_back_to_customer(client):
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c4", "role": "superuser"}) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert CAPTURED["role"] == ROLE_CUSTOMER


def test_runner_can_grant_higher_role_internally(monkeypatch):
    """进程内调用方仍可申请更高权限（不走 HTTP 参数）。"""
    from app.agent.runner import AgentRunner, RunRequest

    captured: dict[str, object] = {}

    def factory():
        agent = ScriptedCustomerServiceAgent(ROLE_AGENT)
        captured["role"] = agent.trace.session_role
        return agent

    runner = AgentRunner(agent_factory=factory)
    req = RunRequest(message="你好", role=ROLE_AGENT, load_history=False, persist_memory=False)
    import asyncio

    async def _run():
        async for _ in runner.run_stream(req):
            pass

    asyncio.run(_run())
    assert captured["role"] == ROLE_AGENT
    assert "file_operation" in CAPTURED["visible"]
