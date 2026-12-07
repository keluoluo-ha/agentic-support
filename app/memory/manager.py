"""记忆管理器：统一编排三层记忆（第六阶段）。

    ┌─ 短期记忆（工作记忆）  BudgetedMemory  —— 进程内，本轮对话的 token 预算窗口
    ├─ 长期记忆（情景+语义）  LongTermMemoryStore —— MySQL 独立表，跨会话
    └─ 客户上下文            ProfileProvider  —— 可插拔，脱敏摘要，always 注入

`MemoryManager` 是 Agent 侧唯一需要接触的记忆入口：

    manager.build_context(user_id)   -> 注入模型的上下文文本
    manager.build_model_messages()   -> 裁剪后的短期消息
    manager.persist_session(...)     -> 会话结束写回长期记忆

2026-12 改造说明：第三层由"情感画像（EmotionProfile）"改为
"可插拔 Profile Provider"（见 `app/memory/profile_provider.py`），
阶段 4 接入 CRM 客户上下文。

设计约束：
- **best-effort**：任何记忆层的失败都不能影响对话主链路；
- **可降级**：DB 不可用 -> 长期记忆为空，Agent 照常工作；
- 不引入新框架，纯 Python + 现有 SQLAlchemy。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from app.memory.governance import (
    GovernanceAction,
    GovernanceResult,
    MemoryGovernance,
    MemorySource,
    is_volatile_fact,
)
from app.memory.long_term import LongTermMemoryStore, RecalledMemory, get_long_term_store
from app.memory.short_term import DEFAULT_MEMORY_TOKEN_BUDGET, BudgetedMemory
from app.schema import Message

logger = logging.getLogger(__name__)


@dataclass
class MemoryContext:
    """一次构建出来的记忆上下文。"""

    text: str = ""
    profile: dict[str, Any] = field(default_factory=dict)
    facts: list[dict[str, Any]] = field(default_factory=list)
    summaries: list[dict[str, Any]] = field(default_factory=list)
    degraded: bool = False
    # 阶段 3.3：召回时的治理标记 —— 被拦下的实时业务事实不参与注入
    volatile_skipped: list[str] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not self.text

    def to_dict(self) -> dict[str, Any]:
        return {
            "chars": len(self.text),
            "profile": self.profile,
            "facts": self.facts,
            "summary_count": len(self.summaries),
            "degraded": self.degraded,
            "volatile_skipped": list(self.volatile_skipped),
        }


class MemoryManager:
    """记忆管理器。"""

    def __init__(
        self,
        *,
        short_term: BudgetedMemory | None = None,
        long_term: LongTermMemoryStore | None = None,
        max_context_chars: int = 1500,
        enable_profile: bool = True,
        governance: MemoryGovernance | None = None,
        enable_governance: bool = True,
    ) -> None:
        self.short_term = short_term or BudgetedMemory(max_tokens=DEFAULT_MEMORY_TOKEN_BUDGET)
        self.long_term = long_term or get_long_term_store()
        self.max_context_chars = max_context_chars
        self.enable_profile = enable_profile
        # 阶段 3.3：记忆治理（脱敏 / 业务事实过滤 / 冲突裁决）
        self.governance = governance or MemoryGovernance()
        self.enable_governance = enable_governance
        # 最近一次治理结果（供 Trace / 调试）
        self.last_governance: list[GovernanceResult] = []

    # -- 短期记忆 -----------------------------------------------------------
    def add_message(self, message: Message) -> None:
        self.short_term.add_message(message)

    def model_messages(self) -> list[Message]:
        """给模型的消息（已按 token 预算裁剪）。"""
        return self.short_term.trimmed_messages()

    def memory_usage(self) -> dict[str, Any]:
        return self.short_term.usage()

    # -- 长期记忆 -----------------------------------------------------------
    def build_context(self, user_id: str | None) -> MemoryContext:
        """构建注入模型的记忆上下文（画像 always 注入）。"""
        if not user_id:
            return MemoryContext()

        try:
            recalled: RecalledMemory = self.long_term.recall(
                user_id, include_profile=self.enable_profile
            )
        except Exception:
            logger.exception("build memory context failed user_id=%s", user_id)
            return MemoryContext(degraded=True)

        text = self.long_term.render_context(
            recalled, max_chars=self.max_context_chars
        )
        # 阶段 3.3：读取侧兜底 —— 即使库里存了历史遗留的实时事实，
        # 召回时也不把它注入模型（老数据没有经过治理器的过滤）。
        volatile_skipped: list[str] = []
        if self.enable_governance:
            filtered_facts = []
            for fact in recalled.facts:
                volatile, category = is_volatile_fact(
                    f"{fact.get('key', '')} {fact.get('value', '')}"
                )
                if volatile:
                    volatile_skipped.append(f"{fact.get('key', '')}({category})")
                    continue
                filtered_facts.append(fact)
            recalled.facts = filtered_facts
            text = self.long_term.render_context(
                recalled, max_chars=self.max_context_chars
            )

        return MemoryContext(
            text=text,
            profile=recalled.profile,
            facts=recalled.facts,
            summaries=recalled.summaries,
            volatile_skipped=volatile_skipped,
        )

    def persist_session(
        self,
        user_id: str | None,
        conversation_id: str | None,
        *,
        summary: str = "",
        task_id: str | None = None,
        key_points: list[str] | None = None,
        topics: list[str] | None = None,
        importance: int = 3,
        facts: dict[str, str] | None = None,
        fact_sources: dict[str, str] | None = None,
        source: str = MemorySource.SESSION,
    ) -> list[GovernanceResult]:
        """会话结束时写回长期记忆（best-effort）。

        阶段 3.3：写入前先过**治理器**：
        - 情景记忆：脱敏 + 过滤实时业务事实；
        - 语义事实：脱敏 + 过滤实时业务事实 + 冲突检测 + 来源优先级裁决。

        返回每一条的治理结果（便于写入 Trace 排查"为什么没记住"）。
        """
        if not user_id:
            return []

        results: list[GovernanceResult] = []

        if summary:
            if self.enable_governance:
                result = self.governance.govern_summary(summary, source=source)
                results.append(result)
                if not result.accepted:
                    logger.info(
                        "skip summary persist user_id=%s action=%s reason=%s",
                        user_id, result.action, result.reason,
                    )
                else:
                    self.long_term.save_summary(
                        user_id,
                        conversation_id or "",
                        result.content,
                        task_id=task_id,
                        key_points=key_points,
                        topics=topics,
                        importance=importance,
                    )
            else:
                self.long_term.save_summary(
                    user_id,
                    conversation_id or "",
                    summary,
                    task_id=task_id,
                    key_points=key_points,
                    topics=topics,
                    importance=importance,
                )

        for key, value in (facts or {}).items():
            fact_source = (fact_sources or {}).get(key, source)
            if self.enable_governance:
                existing = self._existing_fact(user_id, key)
                result = self.governance.govern_fact(
                    key, value, source=fact_source, existing=existing,
                )
                results.append(result)
                if not result.accepted:
                    logger.info(
                        "skip fact persist user_id=%s key=%s action=%s reason=%s",
                        user_id, key, result.action, result.reason,
                    )
                    continue
                self.long_term.upsert_fact(
                    user_id, key, result.content, source=fact_source,
                )
            else:
                self.long_term.upsert_fact(user_id, key, value, source=fact_source)

        self.last_governance = results
        return results

    def _existing_fact(self, user_id: str, key: str) -> dict[str, Any] | None:
        """取已存在的同 key 事实（用于冲突检测）。失败返回 None。"""
        try:
            recalled = self.long_term.recall(user_id, fact_limit=50, include_profile=False)
        except Exception:
            logger.exception("load existing fact failed user_id=%s key=%s", user_id, key)
            return None
        for fact in recalled.facts:
            if fact.get("key") == key:
                return fact
        return None

    # -- 客户上下文 ---------------------------------------------------------
    def profile(self, user_id: str | None) -> dict[str, Any]:
        """读取客户上下文画像（脱敏摘要）。"""
        if not user_id:
            return {}
        try:
            return self.long_term.recall(user_id, include_profile=True).profile
        except Exception:
            logger.exception("load profile failed user_id=%s", user_id)
            return {}


# 全局默认实例
_manager: MemoryManager | None = None


def get_memory_manager() -> MemoryManager:
    """获取全局记忆管理器。"""
    global _manager
    if _manager is None:
        _manager = MemoryManager()
    return _manager
