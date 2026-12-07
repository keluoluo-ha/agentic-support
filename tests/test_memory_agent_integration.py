"""第六阶段：记忆体系与 Agent 的集成测试。

验证：
- 记忆上下文（画像 + 长期记忆）注入模型 system message；
- 短期记忆按 token 预算裁剪后传给模型；
- 无 user_id 时不注入任何记忆上下文；
- DB 不可用时降级，主链路不受影响。
"""
from __future__ import annotations

import pytest

from app.agent.toolcall_agent import ToolCallAgent
from app.agent.trace import StepKind
from app.memory.long_term import LongTermMemoryStore
from app.memory.manager import MemoryManager
from app.memory.short_term import BudgetedMemory
from app.schema import Message
from app.tools.tool_collection import ToolCollection
from tests.fakes import FakeLLM


def _message_parts(messages) -> list[tuple[str, str]]:
    parts = []
    for msg in messages:
        if isinstance(msg, dict):
            parts.append((msg.get("role", ""), msg.get("content", "") or ""))
        else:
            role = getattr(msg, "role", "")
            role = getattr(role, "value", role)
            parts.append((str(role), getattr(msg, "content", "") or ""))
    return parts


def build_agent(scripts, *, manager=None, max_tokens=4000) -> ToolCallAgent:
    agent = ToolCallAgent(ToolCollection())
    agent.llm = FakeLLM(scripts)
    agent.system_prompt = "你是测试助手"
    if manager is not None:
        agent.memory_manager = manager
        agent.memory = manager.short_term
    else:
        agent.memory = BudgetedMemory(max_tokens=max_tokens)
        agent.memory_manager = MemoryManager(short_term=agent.memory)
    return agent


@pytest.mark.asyncio
async def test_memory_context_injected_into_prompt():
    """长期记忆上下文应作为独立 system message 注入。"""
    class StubStore(LongTermMemoryStore):
        def recall(self, user_id, **kwargs):
            from app.memory.long_term import RecalledMemory

            return RecalledMemory(
                profile={"membership_level": "金卡", "ticket_count": 2},
                facts=[{"key": "channel", "value": "官方商城", "description": "客户订单来自官方商城"}],
                summaries=[{"summary": "上次咨询过退款流程", "key_points": []}],
            )

    manager = MemoryManager(long_term=StubStore())
    agent = build_agent(["好的。"], manager=manager)
    agent.bind_context(user_id="u1", conversation_id="c1")

    await agent.run("我要退款")

    contents = _message_parts(agent.llm.calls[0]["messages"])
    system_texts = [c for r, c in contents if r == "system"]
    joined = "\n".join(system_texts)
    assert "客户上下文" in joined
    assert "官方商城" in joined


@pytest.mark.asyncio
async def test_no_user_id_means_no_memory_context():
    agent = build_agent(["好的。"])
    await agent.run("我要退款")

    contents = _message_parts(agent.llm.calls[0]["messages"])
    joined = "\n".join(c for r, c in contents if r == "system")
    assert "客户上下文" not in joined
    assert agent.memory_context == ""


@pytest.mark.asyncio
async def test_memory_context_recorded_in_trace():
    class StubStore(LongTermMemoryStore):
        def recall(self, user_id, **kwargs):
            from app.memory.long_term import RecalledMemory

            return RecalledMemory(profile={"membership_level": "金卡"})

    manager = MemoryManager(long_term=StubStore())
    agent = build_agent(["好的。"], manager=manager)
    agent.bind_context(user_id="u1")
    await agent.run("测试")

    kinds = [s.kind for s in agent.trace.steps]
    assert StepKind.MEMORY_CONTEXT in kinds
    assert agent.trace.memory_context_chars > 0
    assert agent.execution.memory_context


@pytest.mark.asyncio
async def test_db_failure_degrades_gracefully():
    """记忆层故障不能影响对话主链路。"""
    from app.memory.long_term import LongTermMemoryStore as _LTS

    class BrokenStore(_LTS):
        def recall(self, *args, **kwargs):
            raise RuntimeError("DB down")

    manager = MemoryManager(long_term=BrokenStore())
    agent = build_agent(["模型正常回答"], manager=manager)
    agent.bind_context(user_id="u1")

    result = await agent.run("你好")
    assert "模型正常回答" in result


@pytest.mark.asyncio
async def test_short_term_memory_is_trimmed_before_model_call():
    """传给模型的消息应已按 token 预算裁剪。"""
    manager = MemoryManager(short_term=BudgetedMemory(max_tokens=150, keep_recent_messages=2))
    agent = build_agent(["好的。"], manager=manager)
    agent.bind_context(user_id="u1")

    for i in range(40):
        agent.memory.add_message(Message.user_message(f"第{i}条消息" * 20))

    await agent.run("最后一条")

    sent = agent.llm.calls[0]["messages"]
    assert len(sent) < 45


@pytest.mark.asyncio
async def test_memory_manager_shares_short_term_with_agent():
    """Agent 与 MemoryManager 必须共用同一个短期记忆实例。"""
    manager = MemoryManager()
    agent = build_agent(["好的。"], manager=manager)
    agent.bind_context(user_id="u1")
    await agent.run("你好")
    assert len(manager.short_term.messages) > 0
    assert manager.short_term is agent.memory
