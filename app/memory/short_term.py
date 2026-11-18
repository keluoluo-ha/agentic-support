"""短期记忆（工作记忆）：带 token 预算的消息窗口。

第六阶段 5.1。

与原 `app/schema.py` 的 `Memory` 的区别：
- 原实现：保留最后 100 条消息（不看 token、硬切、可能切坏 tool 配对）；
- 本实现：按 token 预算裁剪，保留 system + 首轮 + 最近若干轮，
  且**永不破坏 tool_call / tool_result 配对**。

为避免破坏既有调用方（`BaseAgent.memory` 期望有 `.messages` / `.add_message()`），
本类保持与 `Memory` 兼容的接口，并额外提供 `trimmed_messages()`。
"""
from __future__ import annotations

import logging
from typing import Any, Iterable

from app.memory.token_budget import (
    TokenBudget,
    estimate_messages_tokens,
    trim_messages,
)
from app.schema import Message, Memory

logger = logging.getLogger(__name__)

# 默认预算：qwen-plus 上下文 128k，日常对话留 4000 token 给记忆足够用
DEFAULT_MEMORY_TOKEN_BUDGET = 4000


class BudgetedMemory(Memory):
    """带 token 预算的短期记忆。

    用法：
        memory = BudgetedMemory(max_tokens=4000)
        memory.add_message(msg)
        ctx = memory.trimmed_messages()   # 裁剪后的消息列表
    """

    # Memory 是 Pydantic 模型，额外属性必须声明为字段
    max_tokens: int = DEFAULT_MEMORY_TOKEN_BUDGET
    keep_first_turns: int = 1
    keep_recent_messages: int = 6

    def __init__(
        self,
        max_tokens: int = DEFAULT_MEMORY_TOKEN_BUDGET,
        *,
        keep_first_turns: int = 1,
        keep_recent_messages: int = 6,
        messages: Iterable[Message] | None = None,
    ) -> None:
        super().__init__(
            messages=list(messages or []),
            max_tokens=max_tokens,
            keep_first_turns=keep_first_turns,
            keep_recent_messages=keep_recent_messages,
        )
        # max_messages 交给 token 预算控制（避免两套截断逻辑打架）
        self.max_messages = 1000

    def trimmed_messages(self) -> list[Message]:
        """返回按预算裁剪后的消息列表（不修改 self.messages）。"""
        budget = TokenBudget(
            max_tokens=self.max_tokens,
            keep_first_turns=self.keep_first_turns,
            keep_recent_messages=self.keep_recent_messages,
        )
        return trim_messages(list(self.messages), budget)

    def current_tokens(self) -> int:
        """当前消息的估算 token 数。"""
        return estimate_messages_tokens(self.messages)

    def usage(self) -> dict[str, Any]:
        """预算使用情况。"""
        budget = TokenBudget(
            max_tokens=self.max_tokens,
            keep_first_turns=self.keep_first_turns,
            keep_recent_messages=self.keep_recent_messages,
        )
        trim_messages(list(self.messages), budget)
        return budget.to_dict()

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return (
            f"BudgetedMemory(messages={len(self.messages)}, "
            f"tokens={self.current_tokens()}/{self.max_tokens})"
        )
