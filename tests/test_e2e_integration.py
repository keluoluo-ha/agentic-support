"""第十阶段（S10）端到端联调测试。

目标：验证前 9 个阶段的改动**没有互相破坏**，整条链路能跑通：

    HTTP SSE
      -> Agent(Harness)  : 执行控制（步数/超时/取消）
      -> Skill 选择       : 规则通道（LLM 通道在单测里不可用，会降级）
      -> Tool 执行       : 角色权限 + 越权拦截 + 失败回灌
      -> RAG 检索        : 统一检索层
      -> 记忆            : 短期预算 + 长期记忆 + 画像注入
      -> Trace           : 落库 + 可观测接口
      -> 评测            : 规则校验 + 归因

**全部离线**：不调用真实 LLM（用 FakeLLM），不连外部服务（用替身）。
"""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.agent.exceptions import ToolPermissionError
from app.agent.harness import AgentHarness, HarnessLimits
from app.agent.customer_service_agent import CustomerServiceAgent
from app.agent.trace import StepKind
from app.main import app
from app.tools.registry import ROLE_ADMIN, ROLE_AGENT, ROLE_CUSTOMER
from tests.conftest import auth_header, register_token
from tests.fakes import FakeLLM

# 阶段 10.1：接口要求 Bearer 凭证
AUTH = auth_header(register_token("u_e2e"))


# ---------------------------------------------------------------------------
# 工具替身
# ---------------------------------------------------------------------------

class RecordingTool:
    """记录调用的工具替身。"""

    def __init__(self, name: str, result: str = "ok", raises: Exception | None = None):
        self.name = name
        self.description = f"测试工具 {name}"
        self.result = result
        self.raises = raises
        self.args_schema = None
        self.calls: list[dict] = []

    def to_param(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {"type": "object", "properties": {}},
        }

    async def ainvoke(self, tool_input: dict):
        self.calls.append(tool_input)
        if self.raises is not None:
            raise self.raises
        return self.result


def build_agent(scripts, *, role: str = ROLE_AGENT, tools=None, llm=None) -> CustomerServiceAgent:
    """构造一个可控的 CustomerServiceAgent（替换 LLM 与工具集）。

    注意：Skill 选择器的 **LLM 通道**和 Agent 主循环共用同一个 LLM 实例。
    单测里如果不禁用 LLM 通道，Skill 路由会"吃掉"脚本队列里的第一个响应，
    导致 Agent 的首轮 tool_call 丢失（测试表现为"工具没被调用"）。
    所以这里显式关掉 LLM 通道，只走**规则通道**（确定性强、零额外 LLM 调用）。
    """
    agent = CustomerServiceAgent(role=role, enable_skills=True)
    agent.llm = llm if llm is not None else FakeLLM(scripts)
    if agent.skill_selector is not None:
        agent.skill_selector.use_llm = False
    if tools is not None:
        from app.tools.tool_collection import ToolCollection

        agent.available_tools = ToolCollection(*tools, role=role)
    return agent


def sse_text(body: str) -> str:
    """把 SSE body 还原成完整文本（去掉 `data: ` 前缀并拼接增量）。"""
    chunks = []
    for line in body.splitlines():
        if line.startswith("data: ") and not line.startswith("data: {"):
            chunks.append(line[len("data: "):])
    return "".join(chunks)


def patch_agent_factory(monkeypatch, factory):
    """把 AgentRunner 的 Agent 工厂替换掉（阶段 2 起 Agent 由 Runner 构造）。

    改造前 controller 直接 ``CustomerServiceAgent(role=...)``，
    所以测试 monkeypatch 的是 controller 模块里的类引用；
    阶段 2 后构造逻辑收敛到 AgentRunner，注入点也随之迁移。
    """
    from app.agent.runner import get_agent_runner

    monkeypatch.setattr(get_agent_runner(), "_agent_factory", factory)


# ---------------------------------------------------------------------------
# ① SSE 全链路
# ---------------------------------------------------------------------------

def test_sse_full_chain_produces_text_and_done(monkeypatch):
    """SSE 协议保持不变：text 增量 + done 事件。"""
    patch_agent_factory(
        monkeypatch, lambda: build_agent(["我理解你的压力，先深呼吸。"], role=ROLE_CUSTOMER)
    )
    client = TestClient(app)
    with client.stream(
        "GET", "/api/ai/manus/chat",
        params={"message": "我压力好大", "chatId": "s10-1"},
        headers=AUTH,
    ) as resp:
        assert resp.status_code == 200
        body = "".join(chunk for chunk in resp.iter_text())

    assert "data: " in body
    assert "我理解你的压力" in sse_text(body), "SSE 文本增量应能还原成完整回答"
    assert "event: done" in body


def test_sse_chain_persists_trace_with_skill_and_tokens(monkeypatch):
    """一次 SSE 请求后，Trace 里应同时有 Skill 选择、模型调用和 token 统计。"""
    from sqlalchemy import select

    from app.agent.trace_store import AgentTraceRecord
    from app.db.session import SessionLocal

    patch_agent_factory(
        monkeypatch, lambda: build_agent(["好的呀。"], role=ROLE_CUSTOMER)
    )
    client = TestClient(app)
    with client.stream(
        "GET", "/api/ai/manus/chat",
        params={"message": "我最近很焦虑睡不着", "chatId": "s10-trace"},
        headers=AUTH,
    ) as resp:
        body = "".join(chunk for chunk in resp.iter_text())

    assert "event: done" in body

    with SessionLocal() as db:
        row = db.scalars(
            select(AgentTraceRecord).where(AgentTraceRecord.conversation_id == "s10-trace")
        ).first()
    assert row is not None
    assert row.total_tokens > 0
    assert row.skill_names is not None


def test_sse_role_restricts_tools(monkeypatch):
    """customer 角色不应看到 agent/admin 专属工具。

    阶段 2：HTTP 请求参数里的 role 不再被信任，一律按 customer 执行。
    """
    captured: dict = {}

    class CapturingAgent(CustomerServiceAgent):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            captured["tools"] = [p["name"] for p in self.available_tools.to_params()]

    patch_agent_factory(monkeypatch, lambda: CapturingAgent(role=ROLE_CUSTOMER))
    client = TestClient(app)
    with client.stream(
        "GET", "/api/ai/manus/chat",
        params={"message": "你好"},
        headers=AUTH,
    ) as resp:
        "".join(chunk for chunk in resp.iter_text())

    tool_names = captured["tools"]
    assert "terminal" not in tool_names, "terminal 工具已移除"
    assert "file_operation" not in tool_names, "customer 不应看到文件写入工具"


# ---------------------------------------------------------------------------
# ② Harness × Skill × 工具：失败回灌不中断
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_tool_failure_is_turned_into_observation_and_continues():
    """工具报错 -> 回灌 Observation -> 模型继续给出最终回答（不中断整轮）。"""
    failing = RecordingTool("knowledge_base", raises=RuntimeError("向量库不可用"))
    agent = build_agent([
        {"tools": [("knowledge_base", {"query": "异地"})]},
        "虽然检索失败了，但我可以先给你一些通用的沟通建议。",
    ], tools=[failing])

    result = await agent.run("异地恋怎么沟通")

    assert "通用" in result or "沟通" in result
    assert failing.calls, "工具应该被调用过"
    failed_steps = [s for s in agent.trace.steps if s.status.value == "FAILED"]
    assert failed_steps, "失败的工具调用应记入 Trace"
    assert failed_steps[0].error_code


@pytest.mark.asyncio
async def test_permission_error_is_not_retried_and_recorded():
    """权限拦截（PERMISSION）不应重试，且错误码正确。"""
    denied = RecordingTool(
        "file_operation", raises=ToolPermissionError("敏感文件不可读", tool_name="file_operation")
    )
    agent = build_agent([
        {"tools": [("file_operation", {"action": "read", "path": ".env"})]},
        "抱歉，出于安全考虑我无法读取该文件。",
    ], tools=[denied])

    await agent.run("帮我读一下 .env")

    assert len(denied.calls) == 1, "权限错误不应重试"
    failed = [s for s in agent.trace.steps if s.status.value == "FAILED"]
    assert failed
    assert failed[0].error_code == "TOOL_PERMISSION"


@pytest.mark.asyncio
async def test_harness_enforces_max_steps():
    """步数上限应生效（Agent 不会无限循环）。"""
    class LoopingAgent(CustomerServiceAgent):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.llm = FakeLLM([
                {"tools": [("knowledge_base", {"query": f"q{i}"})]} for i in range(20)
            ])

        async def step(self):
            self.current_steps += 1
            self.execution.current_step = self.current_steps
            return "还在处理"

    agent = LoopingAgent(role=ROLE_AGENT, enable_skills=False)
    harness = AgentHarness(agent, HarnessLimits(max_steps=3, max_tool_calls=10))
    result = await harness.run("一直循环")

    assert result.status.value != "SUCCESS"
    assert agent.current_steps <= 4


# ---------------------------------------------------------------------------
# ③ 记忆全链路
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_memory_context_injected_and_recorded():
    """长期记忆上下文应注入 system message 并记入 Trace。"""
    from app.memory.long_term import LongTermMemoryStore, RecalledMemory
    from app.memory.manager import MemoryManager

    class StubStore(LongTermMemoryStore):
        def recall(self, user_id, **kwargs):
            return RecalledMemory(
                profile={"emotion_score": 30},
                facts=[{"key": "partner", "value": "异地女友"}],
                summaries=[{"summary": "上次聊过沟通问题"}],
            )

    agent = build_agent(["我理解你。"])
    agent.memory_manager = MemoryManager(long_term=StubStore())
    agent.memory = agent.memory_manager.short_term
    agent.bind_context(user_id="u-s10", conversation_id="c-s10")

    await agent.run("我还是很难过")

    assert agent.trace.memory_context_chars > 0
    assert StepKind.MEMORY_CONTEXT in [s.kind for s in agent.trace.steps]

    joined = "\n".join(
        str(getattr(m, "content", "")) for m in agent.llm.calls[0]["messages"]
    )
    assert "异地女友" in joined


@pytest.mark.asyncio
async def test_no_user_id_no_memory_injection():
    agent = build_agent(["好的。"])
    agent.bind_context(user_id=None)
    await agent.run("你好")

    assert agent.memory_context == ""
    assert agent.trace.memory_context_chars == 0


# ---------------------------------------------------------------------------
# ④ Skill 选择
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_skill_selection_recorded_in_trace():
    """Skill 选择应写入 Trace（选对与否都能看到证据）。"""
    agent = build_agent(["好的。"])
    await agent.run("我最近压力很大，睡不着")

    skill_steps = [s for s in agent.trace.steps if s.kind == StepKind.SKILL_SELECTION]
    assert skill_steps, "应记录 Skill 选择步骤"
    assert skill_steps[0].skill_reason is not None
    assert agent.execution.loaded_skills is not None


# ---------------------------------------------------------------------------
# ⑤ Trace 可观测接口
# ---------------------------------------------------------------------------

def test_trace_endpoints_work_after_sse(monkeypatch):
    """SSE 跑完后，轨迹列表与详情接口都可用。"""
    patch_agent_factory(
        monkeypatch, lambda: build_agent(["好的。"], role=ROLE_CUSTOMER)
    )
    client = TestClient(app)
    with client.stream(
        "GET", "/api/ai/manus/chat",
        params={"message": "你好", "chatId": "s10-obs"},
        headers=AUTH,
    ) as resp:
        "".join(chunk for chunk in resp.iter_text())

    resp = client.get("/api/ai/manus/traces", params={"limit": 10}, headers=AUTH)
    assert resp.status_code == 200
    traces = resp.json()
    assert isinstance(traces, list)

    detail = client.get(
        f"/api/ai/manus/traces/{traces[0]['taskId']}", headers=AUTH
    )
    assert detail.status_code == 200
    data = detail.json()
    assert "steps" in data
    assert "session_role" in data


def test_task_list_endpoint(monkeypatch):
    patch_agent_factory(
        monkeypatch, lambda: build_agent(["好的。"], role=ROLE_CUSTOMER)
    )
    client = TestClient(app)
    with client.stream(
        "GET", "/api/ai/manus/chat",
        params={"message": "你好", "chatId": "s10-task"},
        headers=AUTH,
    ) as resp:
        "".join(chunk for chunk in resp.iter_text())

    resp = client.get("/api/ai/manus/tasks", params={"limit": 5}, headers=AUTH)
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)


# ---------------------------------------------------------------------------
# ⑥ 评测链路能吃 Agent 的真实 Trace
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_evaluator_can_consume_real_agent_trace():
    """评测器能直接吃真实 Agent 的 Trace，提取出 Skill/工具/token。"""
    from evaluation.agent_evaluator import extract_agent_facts
    from evaluation.metrics import rule_pass
    from evaluation.models import EvalCase

    failing = RecordingTool("knowledge_base", raises=RuntimeError("boom"))
    agent = build_agent([
        {"tools": [("knowledge_base", {"query": "x"})]},
        "我理解你的压力，可以先深呼吸调整一下节奏，慢慢来。",
    ], tools=[failing])
    await agent.run("我压力好大")

    facts = extract_agent_facts(agent)
    assert "knowledge_base" in facts["called_tools"]
    assert facts["tool_errors"] == 1
    assert facts["failed_tool_steps"], "失败的工具调用应被提取出来"
    assert facts["tokens"] > 0

    case = EvalCase(
        case_id="S10-01", scenario="情感陪伴", user_input="我压力好大",
        key_requirements=["理解", "压力"],
    )
    rule = rule_pass(case, agent.execution.final_result or "")
    assert rule.keyword_coverage > 0


# ---------------------------------------------------------------------------
# ⑦ 角色权限端到端
# ---------------------------------------------------------------------------

def test_role_matrix_tool_visibility():
    """三档角色的工具可见性符合约定。

    注意：`terminal` 工具已在客服场景彻底移除，任何角色都看不到。
    """
    customer = {p["name"] for p in CustomerServiceAgent(role=ROLE_CUSTOMER).available_tools.to_params()}
    agent = {p["name"] for p in CustomerServiceAgent(role=ROLE_AGENT).available_tools.to_params()}
    admin = {p["name"] for p in CustomerServiceAgent(role=ROLE_ADMIN).available_tools.to_params()}

    assert "terminal" not in customer, "terminal 已移除"
    assert "terminal" not in admin, "terminal 已移除"
    assert "file_operation" in agent, "agent 可写工作目录文件"
    assert "file_operation" not in customer, "customer 不能写文件"
    assert "knowledge_base" in customer, "customer 可只读检索"
    assert customer <= agent <= admin, "角色可见性应单调递增"
