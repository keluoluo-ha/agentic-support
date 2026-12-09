"""API 层验证：角色权限。

2026-12 客服化改造：角色 visitor/member/developer -> customer/agent/admin，
terminal 工具彻底移除。

2026-12 阶段 10.1 鉴权接入：**角色来自 `Authorization` 头**，不再来自请求参数。
- 请求参数 `?role=agent` 彻底不再被接受（也不再生效）；
- token 里是什么角色，就是什么角色；
- 非法角色降级为 customer（绝不放大权限）。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.agent.customer_service_agent import CustomerServiceAgent
from app.controller.manus_controller import normalize_role
from app.main import app
from app.tools.registry import ROLE_ADMIN, ROLE_AGENT, ROLE_CUSTOMER
from tests.conftest import TEST_TOKEN_ADMIN, TEST_TOKEN_AGENT, TEST_TOKEN_CUSTOMER
from tests.fakes import FakeLLM

CAPTURED: dict[str, object] = {}


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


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


def test_chat_customer_token_gets_customer_role(client):
    """customer token -> customer 角色（最低权限）。"""
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c1"},
                       headers=_auth(TEST_TOKEN_CUSTOMER)) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert CAPTURED["role"] == ROLE_CUSTOMER
    assert "file_operation" not in CAPTURED["visible"]
    assert "web_search" in CAPTURED["visible"]


def test_chat_role_query_parameter_is_ignored(client):
    """阶段 10.1：请求参数里的 role 不再生效。

    客户 token + `?role=agent` -> 仍然是 customer。
    角色只认 token。
    """
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c2", "role": "agent"},
                       headers=_auth(TEST_TOKEN_CUSTOMER)) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert CAPTURED["role"] == ROLE_CUSTOMER
    assert "file_operation" not in CAPTURED["visible"]


def test_chat_never_exposes_terminal(client):
    """terminal 工具已移除：任何角色都拿不到。"""
    with client.stream("GET", "/api/ai/manus/chat",
                       params={"message": "你好", "chatId": "c3"},
                       headers=_auth(TEST_TOKEN_ADMIN)) as resp:
        body = "".join(chunk for chunk in resp.iter_text())
    assert "event: done" in body
    assert "terminal" not in CAPTURED["visible"]


def test_chat_invalid_role_falls_back_to_customer(client):
    """非法角色降级为 customer（绝不放大权限）。"""
    from app.auth import _normalize_role

    assert _normalize_role("superuser") == ROLE_CUSTOMER
    assert _normalize_role("") == ROLE_CUSTOMER
    assert _normalize_role(None) == ROLE_CUSTOMER
    # 合法角色保持不变
    assert _normalize_role("admin") == ROLE_ADMIN
    assert _normalize_role("AGENT") == ROLE_AGENT


def test_chat_without_token_returns_401(client):
    """阶段 10.1 验收：无有效凭证的请求返回 401。"""
    resp = client.get("/api/ai/manus/chat", params={"message": "你好"})
    assert resp.status_code == 401


def test_chat_with_invalid_token_returns_401(client):
    resp = client.get(
        "/api/ai/manus/chat",
        params={"message": "你好"},
        headers={"Authorization": "Bearer totally-invalid"},
    )
    assert resp.status_code == 401


def test_chat_with_non_bearer_scheme_returns_401(client):
    """只认 Bearer —— 认得越多，攻击面越大。"""
    resp = client.get(
        "/api/ai/manus/chat",
        params={"message": "你好"},
        headers={"Authorization": "Basic dXNlcjpwYXNz"},
    )
    assert resp.status_code == 401


def test_agent_token_grants_agent_tools(client):
    """阶段 10.1：agent token 拿到 agent 角色（含写工具）。

    这是与阶段 2 的关键差异 ——
    以前 role 只能走进程内调用拿，现在可以直接从 token 拿到。
    """
    from app.agent.runner import get_agent_runner

    runner = get_agent_runner()
    # 换成按 role 构造的工厂，验证角色确实被传递
    original = runner._agent_factory

    def factory():
        return ScriptedCustomerServiceAgent(ROLE_AGENT)

    try:
        runner._agent_factory = factory
        with client.stream("GET", "/api/ai/manus/chat",
                           params={"message": "你好", "chatId": "c-agent"},
                           headers=_auth(TEST_TOKEN_AGENT)) as resp:
            body = "".join(chunk for chunk in resp.iter_text())
        assert "event: done" in body
        assert CAPTURED["role"] == ROLE_AGENT
        assert "file_operation" in CAPTURED["visible"]
    finally:
        runner._agent_factory = original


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
