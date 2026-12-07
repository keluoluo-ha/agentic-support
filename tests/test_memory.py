"""第六阶段测试：记忆体系（短期 token 预算 + 长期记忆 + 画像注入）。

覆盖任务书第五阶段：
- 5.1 短期记忆 token 预算
- 5.2 长期记忆（情景 + 语义，数据库独立建表）
- 5.3 情感画像注入
"""
from __future__ import annotations

import pytest

from app.memory.long_term import LongTermMemoryStore, RecalledMemory
from app.memory.manager import MemoryContext, MemoryManager
from app.memory.models import MemoryFact, MemoryLongTerm
from app.memory.short_term import BudgetedMemory
from app.memory.token_budget import (
    TokenBudget,
    estimate_message_tokens,
    estimate_messages_tokens,
    estimate_tokens,
    trim_messages,
)
from app.schema import Function, Message, ToolCall


# ---------------------------------------------------------------------------
# token 估算
# ---------------------------------------------------------------------------

def test_estimate_tokens_empty():
    assert estimate_tokens("") == 0
    assert estimate_tokens(None) == 0


def test_estimate_tokens_chinese():
    # 中文约 1 字 1 token
    assert estimate_tokens("我最近很焦虑") >= 5


def test_estimate_tokens_english():
    assert estimate_tokens("hello world") >= 1


def test_estimate_tokens_monotonic():
    short = estimate_tokens("短")
    long = estimate_tokens("这是一段明显更长的中文文本用来对比")
    assert long > short


def test_estimate_message_tokens_counts_tool_calls():
    plain = Message.assistant_message("hi")
    with_tools = Message.from_tool_calls(
        [ToolCall(id="1", function=Function(name="web_search", arguments='{"query":"x"}'))],
        "hi",
    )
    assert estimate_message_tokens(with_tools) > estimate_message_tokens(plain)


def test_estimate_messages_tokens():
    messages = [Message.user_message("你好"), Message.assistant_message("你好呀")]
    assert estimate_messages_tokens(messages) > 0


# ---------------------------------------------------------------------------
# 裁剪
# ---------------------------------------------------------------------------

def test_trim_keeps_everything_when_within_budget():
    messages = [Message.user_message("你好"), Message.assistant_message("你好呀")]
    budget = TokenBudget(max_tokens=10000)
    kept = trim_messages(messages, budget)
    assert len(kept) == 2
    assert budget.dropped_messages == 0


def test_trim_drops_old_messages_when_over_budget():
    messages = [Message.user_message(f"第{i}条消息" * 20) for i in range(50)]
    budget = TokenBudget(max_tokens=200, keep_first_turns=1, keep_recent_messages=3)
    kept = trim_messages(messages, budget)
    assert len(kept) < len(messages)
    assert budget.dropped_messages > 0


def test_trim_keeps_system_messages():
    """system 消息永不丢（角色提示 + Skill 指令）。"""
    messages = [Message.system_message("你是助手")] + [
        Message.user_message(f"第{i}条" * 30) for i in range(30)
    ]
    budget = TokenBudget(max_tokens=150, keep_first_turns=1, keep_recent_messages=2)
    kept = trim_messages(messages, budget)
    assert any(m.role == "system" for m in kept)
    assert kept[0].role == "system"


def test_trim_keeps_first_user_message():
    """首轮 user 消息保留（用户最初的核心诉求）。"""
    messages = [Message.user_message("我很难过" * 20)]
    messages += [Message.user_message(f"后续第{i}条" * 30) for i in range(30)]
    budget = TokenBudget(max_tokens=150, keep_first_turns=1, keep_recent_messages=2)
    kept = trim_messages(messages, budget)
    assert any("我很难过" in (m.content or "") for m in kept)


def test_trim_keeps_recent_messages():
    messages = [Message.user_message(f"第{i}条" * 30) for i in range(30)]
    budget = TokenBudget(max_tokens=200, keep_recent_messages=3)
    kept = trim_messages(messages, budget)
    assert any("第29条" in (m.content or "") for m in kept)


def test_trim_preserves_tool_call_pairing():
    """tool_call 与其 tool_result 必须成对保留（否则模型 API 报 400）。"""
    call = ToolCall(id="call-1", function=Function(name="web_search", arguments="{}"))
    messages = [Message.user_message("搜一下" * 10)]
    for i in range(20):
        messages.append(Message.from_tool_calls([call], ""))
        messages.append(Message.tool_message("结果" * 30, "web_search", "call-1"))
        messages.append(Message.assistant_message("好的" * 20))
    budget = TokenBudget(max_tokens=200, keep_recent_messages=4)
    kept = trim_messages(messages, budget)

    kept_call_ids = {c.id for m in kept if m.tool_calls for c in m.tool_calls}
    kept_result_ids = {m.tool_call_id for m in kept if m.role == "tool" and m.tool_call_id}
    # 每个保留的 tool_call 都有对应的 tool 结果
    assert kept_call_ids.issubset(kept_result_ids)


def test_trim_does_not_mutate_input():
    messages = [Message.user_message(f"第{i}条" * 30) for i in range(30)]
    original = list(messages)
    trim_messages(messages, TokenBudget(max_tokens=100))
    assert messages == original


def test_trim_empty_list():
    assert trim_messages([], TokenBudget(max_tokens=100)) == []


# ---------------------------------------------------------------------------
# BudgetedMemory
# ---------------------------------------------------------------------------

def test_budgeted_memory_interface_compatible():
    memory = BudgetedMemory(max_tokens=1000)
    memory.add_message(Message.user_message("你好"))
    assert len(memory.messages) == 1
    assert memory.messages[0].content == "你好"
    assert memory.get_recent_messages(1)[0].content == "你好"


def test_budgeted_memory_trimmed_messages():
    memory = BudgetedMemory(max_tokens=120, keep_recent_messages=2)
    for i in range(40):
        memory.add_message(Message.user_message(f"第{i}条消息" * 20))
    trimmed = memory.trimmed_messages()
    assert len(trimmed) < len(memory.messages)
    assert estimate_messages_tokens(trimmed) <= 200  # 估算有误差，留余量


def test_budgeted_memory_usage():
    memory = BudgetedMemory(max_tokens=1000)
    memory.add_message(Message.user_message("你好"))
    usage = memory.usage()
    assert usage["kept_messages"] == 1
    assert usage["max_tokens"] == 1000


def test_budgeted_memory_current_tokens():
    memory = BudgetedMemory()
    memory.add_message(Message.user_message("测试内容"))
    assert memory.current_tokens() > 0


# ---------------------------------------------------------------------------
# 长期记忆：渲染（不依赖 DB）
# ---------------------------------------------------------------------------

def _recalled_with_profile() -> RecalledMemory:
    return RecalledMemory(
        summaries=[{
            "conversation_id": "c1",
            "summary": "客户咨询订单退款流程后确认走人工工单",
            "key_points": ["订单", "退款流程"],
            "topics": ["售后"],
            "importance": 4,
            "created_at": "2026-11-01T10:00:00",
        }],
        facts=[{
            "key": "customer_level",
            "value": "gold",
            "category": "profile",
            "description": "客户为金卡会员",
            "confidence": 80,
        }],
        profile={
            "membership_level": "金卡",
            "ticket_count": 5,
            "complaint_preference": "偏好电话回访",
            "preferred_contact": "138****8000",
            "service_notes": "工作日下午联系更方便",
        },
    )


def test_render_context_includes_profile():
    text = LongTermMemoryStore.render_context(_recalled_with_profile())
    assert "客户上下文" in text
    assert "金卡" in text
    assert "历史工单数" in text
    assert "5" in text


def test_render_context_excludes_emotional_fields():
    """情感字段不再出现在上下文中。"""
    recalled = _recalled_with_profile()
    recalled.profile = {
        "emotion_score": 35,
        "emotion_tags": ["焦虑"],
        "pressure_level": "HIGH",
        "membership_level": "金卡",
    }
    text = LongTermMemoryStore.render_context(recalled)
    assert "客户上下文" in text
    assert "焦虑" not in text
    assert "35/100" not in text
    assert "压力水平" not in text


def test_render_context_includes_facts_and_summaries():
    text = LongTermMemoryStore.render_context(_recalled_with_profile())
    assert "已知事实" in text
    assert "客户为金卡会员" in text
    assert "历史对话要点" in text
    assert "订单退款流程" in text


def test_render_context_empty():
    assert LongTermMemoryStore.render_context(RecalledMemory()) == ""


def test_render_context_respects_max_chars():
    recalled = _recalled_with_profile()
    recalled.summaries = [{
        "summary": "很长的摘要" * 100,
        "key_points": [],
        "topics": [],
        "importance": 3,
        "created_at": None,
    }]
    text = LongTermMemoryStore.render_context(recalled, max_chars=300)
    assert len(text) <= 320


def test_render_context_keeps_profile_when_truncating():
    """超预算时优先保住客户上下文（always 注入，且最重要）。"""
    recalled = _recalled_with_profile()
    recalled.summaries = [{
        "summary": "很长的摘要" * 100,
        "key_points": [],
        "topics": [],
        "importance": 3,
        "created_at": None,
    }]
    text = LongTermMemoryStore.render_context(recalled, max_chars=300)
    assert "客户上下文" in text


# ---------------------------------------------------------------------------
# MemoryManager（DB 不可用时降级）
# ---------------------------------------------------------------------------

class BrokenStore(LongTermMemoryStore):
    def recall(self, *args, **kwargs):
        raise RuntimeError("DB 不可用")

    def save_summary(self, *args, **kwargs):
        raise RuntimeError("DB 不可用")

    def upsert_fact(self, *args, **kwargs):
        raise RuntimeError("DB 不可用")


def test_manager_degrades_when_db_broken():
    manager = MemoryManager(long_term=BrokenStore())
    context = manager.build_context("user-1")
    assert context.is_empty
    assert context.degraded


def test_manager_no_user_returns_empty():
    manager = MemoryManager()
    context = manager.build_context(None)
    assert context.is_empty


def test_manager_persist_without_user_is_noop():
    manager = MemoryManager(long_term=BrokenStore())
    manager.persist_session(None, "c1", summary="x")  # 不应抛异常


def test_manager_model_messages_uses_budget():
    memory = BudgetedMemory(max_tokens=100, keep_recent_messages=2)
    manager = MemoryManager(short_term=memory)
    for i in range(30):
        manager.add_message(Message.user_message(f"第{i}条" * 20))
    messages = manager.model_messages()
    assert len(messages) < 30


def test_manager_memory_usage():
    manager = MemoryManager()
    manager.add_message(Message.user_message("你好"))
    usage = manager.memory_usage()
    assert usage["max_tokens"] > 0
