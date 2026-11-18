"""记忆体系（第六阶段）。

三层结构：
    短期记忆（工作记忆）  app/memory/short_term.py  —— token 预算窗口
    长期记忆              app/memory/long_term.py   —— MySQL 独立表（情景 + 语义）
    情感画像              app/db/models.py          —— EmotionProfile，always 注入

对外入口：
    from app.memory import get_memory_manager, BudgetedMemory, get_long_term_store
"""
from app.memory.long_term import LongTermMemoryStore, RecalledMemory, get_long_term_store
from app.memory.manager import MemoryContext, MemoryManager, get_memory_manager
from app.memory.models import MemoryFact, MemoryLongTerm
from app.memory.short_term import DEFAULT_MEMORY_TOKEN_BUDGET, BudgetedMemory
from app.memory.token_budget import (
    TokenBudget,
    estimate_message_tokens,
    estimate_messages_tokens,
    estimate_tokens,
    trim_messages,
)

__all__ = [
    "BudgetedMemory",
    "DEFAULT_MEMORY_TOKEN_BUDGET",
    "MemoryContext",
    "MemoryManager",
    "get_memory_manager",
    "LongTermMemoryStore",
    "RecalledMemory",
    "get_long_term_store",
    "MemoryFact",
    "MemoryLongTerm",
    "TokenBudget",
    "estimate_tokens",
    "estimate_message_tokens",
    "estimate_messages_tokens",
    "trim_messages",
]
