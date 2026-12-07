"""第四阶段：Skill 与 Agent 的集成测试。

验证：
- 用户输入 -> Skill 选择 -> 指令注入 -> ReAct 执行 -> 指令真正影响了执行；
- Skill 选择过程被记录进 Trace 与统一执行状态；
- 不接 Skill 的 Agent 行为完全不变（向后兼容）。
"""
from __future__ import annotations

import pytest

from app.agent.customer_service_agent import CustomerServiceAgent
from app.agent.toolcall_agent import ToolCallAgent
from app.agent.trace import StepKind
from app.skills.loader import SkillLoader
from app.skills.registry import get_customer_service_registry
from app.skills.selector import SkillSelector
from app.tools.tool_collection import ToolCollection
from tests.fakes import FakeLLM, RecordingTool


def build_skill_agent(scripts, tools=None) -> ToolCallAgent:
    agent = ToolCallAgent(tools or ToolCollection())
    agent.llm = FakeLLM(scripts)
    agent.system_prompt = "你是测试助手"
    registry = get_customer_service_registry(refresh=True)
    agent.attach_skills(
        SkillSelector(registry, default_skill="customer_service", llm=None),
        SkillLoader(registry),
    )
    return agent


@pytest.mark.asyncio
async def test_skill_is_selected_and_recorded():
    """Skill 选择结果要进 Trace 和统一执行状态。"""
    agent = build_skill_agent(["好的，我理解你的需求。"])
    await agent.run("我要退款，政策是什么")

    # Trace 里有 SKILL_SELECTION 记录
    kinds = [s.kind for s in agent.trace.steps]
    assert StepKind.SKILL_SELECTION in kinds

    # 统一执行状态里记录了已加载 Skill
    # 阶段 3.2：退款属于「订单售后」域，不再落到通用 customer_service
    assert [s.name for s in agent.execution.loaded_skills] == ["order_after_sales"]
    assert agent.trace.selected_skills == ["order_after_sales"]


def _message_parts(messages) -> list[tuple[str, str]]:
    """把 Message 对象或 dict 统一成 (role, content) 元组列表。"""
    parts: list[tuple[str, str]] = []
    for msg in messages:
        if isinstance(msg, dict):
            parts.append((msg.get("role", ""), msg.get("content", "") or ""))
        else:
            role = getattr(msg, "role", "")
            role = getattr(role, "value", role)
            parts.append((str(role), getattr(msg, "content", "") or ""))
    return parts


@pytest.mark.asyncio
async def test_skill_instructions_are_injected_into_prompt():
    """选中的 Skill 指令必须进入模型上下文（否则 Skill 没起到作用）。"""
    agent = build_skill_agent(["好的。"])
    await agent.run("怎么修改密码")

    # FakeLLM 记录了每次调用的完整上下文（system_msgs + messages）
    system_contents = []
    for call in agent.llm.calls:
        for role, content in _message_parts(call["messages"]):
            if role == "system":
                system_contents.append(content)
    # instructions.md 的特征内容应出现
    joined = "\n".join(system_contents)
    assert "当前生效技能" in joined
    # 阶段 3.2：修改密码属于「账号与账单」域
    assert "account_billing" in joined


@pytest.mark.asyncio
async def test_skill_context_is_a_separate_system_message():
    """Skill 指令作为独立 system message 注入，不污染角色 prompt。"""
    agent = build_skill_agent(["好的。"])
    await agent.run("怎么修改密码")

    first_call = agent.llm.calls[0]
    contents = _message_parts(first_call["messages"])
    roles = [r for r, _ in contents]
    # 角色 prompt 在前，Skill 指令在后
    assert roles[0] == "system"
    assert any("当前生效技能" in (c or "") for r, c in contents if r == "system")
    # 角色 prompt 与 Skill 指令是两条独立 message
    assert len([c for r, c in contents if r == "system"]) >= 2


@pytest.mark.asyncio
async def test_no_skill_agent_behavior_unchanged():
    """不接 Skill 时，Agent 行为与接入前完全一致。"""
    agent = ToolCallAgent(ToolCollection())
    agent.llm = FakeLLM(["普通回答"])
    agent.system_prompt = "你是测试助手"

    result = await agent.run("随便说点什么")
    assert "普通回答" in result
    # 没有 Skill 选择记录
    assert StepKind.SKILL_SELECTION not in [s.kind for s in agent.trace.steps]
    assert agent.execution.loaded_skills == []


@pytest.mark.asyncio
async def test_customer_service_agent_has_skills_enabled_by_default():
    """CustomerServiceAgent 默认接入 Skill 系统。"""
    agent = CustomerServiceAgent()
    assert agent.skill_selector is not None
    assert agent.skill_loader is not None
    assert agent.skill_selector.registry.has("customer_service")


@pytest.mark.asyncio
async def test_customer_service_agent_can_disable_skills():
    agent = CustomerServiceAgent(enable_skills=False)
    assert agent.skill_selector is None
    assert agent.skill_loader is None


@pytest.mark.asyncio
async def test_skill_selection_does_not_break_tool_flow():
    """选了 Skill 之后，工具调用链路仍然正常。"""
    tool = RecordingTool("web_search", result="搜索结果")
    agent = build_skill_agent([
        {"content": "", "tools": [("web_search", {"query": "退款政策"})]},
        "根据搜索结果给你一些建议。",
    ], ToolCollection(tool))

    result = await agent.run("退款政策是什么，搜一下资料")
    assert "根据搜索结果" in result
    assert len(tool.calls) == 1
    assert StepKind.TOOL_CALL in [s.kind for s in agent.trace.steps]
