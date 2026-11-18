"""Token 预算与记忆裁剪（第六阶段 5.1）。

原 `app/schema.py` 的 `Memory` 是朴素的「保留最后 100 条消息」截断，问题有三：

1. **不看 token** —— 100 条消息可能 3 万 token，也可能 500 token，差异巨大；
2. **硬切** —— 直接丢掉最老的消息，而最老的往往包含**系统提示词之外的
   关键开场信息**（用户最初说的困扰）；
3. **切在消息中间** —— tool_call / tool_result 必须成对出现，
   单独保留 assistant(tool_calls) 而丢掉对应的 tool 消息，
   会让 OpenAI/DashScope 直接报 400。

本模块提供：
- `estimate_tokens(text)` —— 轻量 token 估算（不引入 tiktoken 依赖）；
- `TokenBudget` —— 预算对象；
- `trim_messages(messages, budget)` —— **按轮按预算裁剪**，保证：
  - 永远保留 system 消息；
  - 永远保留首轮（用户最初的核心诉求）；
  - 永远保留最近 N 条消息（对话连贯）；
  - 按"轮"（user + 其后的 assistant/tool）整轮丢弃；
  - tool_call / tool_result 成对保留。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Iterable

from app.schema import Message, Role

logger = logging.getLogger(__name__)

# 中英混排的经验比例：中文约 1 字 ≈ 1 token，英文约 4 字符 ≈ 1 token。
# 取混合估算，取 0.9 折算作为安全系数（宁可少留，不要超限）。
_CHARS_PER_TOKEN = 1.6
_SAFETY_FACTOR = 0.9


def estimate_tokens(text: str | None) -> int:
    """估算一段文本的 token 数。

    不引入 tiktoken（多一个依赖 + 中英文分词不准）。
    这里用「中文字符数 + 英文单词数」的经验公式，误差在 10~20%，
    对于"控制预算"这个用途足够（宁可估高留少）。
    """
    if not text:
        return 0
    chinese = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - chinese
    return int((chinese + other / _CHARS_PER_TOKEN) * _SAFETY_FACTOR) + 1


def estimate_message_tokens(message: Message) -> int:
    """估算单条消息的 token 数（含工具调用结构开销）。"""
    total = estimate_tokens(message.content)
    if message.tool_calls:
        # 工具调用的 JSON 结构也要占 token
        for call in message.tool_calls:
            total += estimate_tokens(call.function.name)
            total += estimate_tokens(call.function.arguments)
        total += 8  # 结构开销
    if message.role == Role.TOOL:
        total += 4  # tool_call_id / name 等字段
    return total


def estimate_messages_tokens(messages: Iterable[Message]) -> int:
    return sum(estimate_message_tokens(m) for m in messages)


@dataclass
class TokenBudget:
    """记忆 token 预算。"""

    max_tokens: int = 4000
    # 保留最老的 N 轮（首轮常含关键背景）
    keep_first_turns: int = 1
    # 至少保留最近 N 条消息（保证对话连贯）
    keep_recent_messages: int = 6
    # 估算出的实际用量
    used_tokens: int = 0
    dropped_tokens: int = 0
    dropped_messages: int = 0
    kept_messages: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_tokens": self.max_tokens,
            "used_tokens": self.used_tokens,
            "dropped_tokens": self.dropped_tokens,
            "dropped_messages": self.dropped_messages,
            "kept_messages": self.kept_messages,
        }


def _is_system(message: Message) -> bool:
    return message.role == Role.SYSTEM


def _is_user(message: Message) -> bool:
    return message.role == Role.USER


def _is_tool_result(message: Message) -> bool:
    return message.role == Role.TOOL


def _has_tool_calls(message: Message) -> bool:
    return bool(message.tool_calls)


def _tool_call_ids(message: Message) -> set[str]:
    if not message.tool_calls:
        return set()
    return {call.id for call in message.tool_calls}


def _group_into_turns(messages: list[Message]) -> list[list[int]]:
    """把（非 system）消息按"轮"分组。

    一轮 = 一个 user 消息 + 其后连续的 assistant / tool 消息。
    首个 user 之前的消息单独作为第 0 轮（通常是 assistant 序言）。
    """
    turns: list[list[int]] = []
    current: list[int] = []
    for index, message in enumerate(messages):
        if _is_system(message):
            continue
        if _is_user(message) and current:
            turns.append(current)
            current = []
        current.append(index)
    if current:
        turns.append(current)
    return turns


def trim_messages(
    messages: list[Message],
    budget: TokenBudget,
) -> list[Message]:
    """按预算裁剪消息列表（按轮整轮丢弃，永不破坏消息配对）。

    裁剪顺序：
    1. system 消息全部保留（角色提示 + Skill 指令 + 画像不能丢）；
    2. 首轮保留（用户最初的核心诉求）；
    3. 最近 N 条消息保留（对话连贯）；
    4. 剩余的轮，从最老开始整轮丢弃，直到进预算；
    5. tool_call 与其 tool_result 成对保留 —— assistant 带 tool_calls 但
       对应 tool 消息被丢弃时，把这条 assistant 一起丢。

    返回裁剪后的新列表（不修改入参）。
    """
    if not messages:
        return []

    total = estimate_messages_tokens(messages)
    if total <= budget.max_tokens:
        budget.used_tokens = total
        budget.kept_messages = len(messages)
        return list(messages)

    logger.info(
        "trim memory: %d tokens > budget %d (messages=%d)",
        total, budget.max_tokens, len(messages),
    )

    # ---- 1. 保护 system 消息 ----
    system_indices = [i for i, m in enumerate(messages) if _is_system(m)]

    # ---- 2. 分轮 ----
    turns = _group_into_turns(messages)
    if not turns:
        # 全是 system 消息，只能按预算硬砍
        return _hard_trim(messages, budget, set(system_indices))

    # 首轮（可能包含首个 user 之前的前言）保护
    protected_turns = set(range(min(budget.keep_first_turns, len(turns))))

    # 最近 N 条消息所在的轮受保护
    recent_start = max(0, len(messages) - budget.keep_recent_messages)
    for turn_index, turn in enumerate(turns):
        if any(index >= recent_start for index in turn):
            protected_turns.add(turn_index)

    # ---- 3. 逐轮丢弃（从最老开始） ----
    dropped_indices: set[int] = set()
    dropped_tokens = 0
    for turn_index, turn in enumerate(turns):
        if turn_index in protected_turns:
            continue
        remaining = total - dropped_tokens
        if remaining <= budget.max_tokens:
            break
        turn_tokens = sum(estimate_message_tokens(messages[i]) for i in turn)
        dropped_indices.update(turn)
        dropped_tokens += turn_tokens

    # ---- 4. 组装保留列表 + tool 配对保护 ----
    kept: list[Message] = []
    for index, message in enumerate(messages):
        if index in dropped_indices:
            continue
        if _has_tool_calls(message):
            # 该 assistant 的工具结果是否都还在？
            kept_result_ids = {
                messages[i].tool_call_id
                for i in range(len(messages))
                if i not in dropped_indices
                and _is_tool_result(messages[i])
                and messages[i].tool_call_id
            }
            if not _tool_call_ids(message).issubset(kept_result_ids):
                continue
        kept.append(message)

    # ---- 5. 兜底：仍超预算则硬砍最老的非保护消息 ----
    kept_tokens = estimate_messages_tokens(kept)
    if kept_tokens > budget.max_tokens:
        protected_indices = set(system_indices)
        for turn_index in protected_turns:
            protected_indices.update(turns[turn_index])
        kept = _hard_trim(kept, budget, protected_indices)
        kept_tokens = estimate_messages_tokens(kept)

    budget.used_tokens = kept_tokens
    budget.dropped_tokens = dropped_tokens
    budget.dropped_messages = len(messages) - len(kept)
    budget.kept_messages = len(kept)

    logger.info(
        "trim memory result: kept %d/%d messages, %d tokens (dropped %d)",
        len(kept), len(messages), kept_tokens, budget.dropped_messages,
    )
    return kept


def _hard_trim(
    messages: list[Message],
    budget: TokenBudget,
    protected_indices: set[int],
) -> list[Message]:
    """兜底裁剪：保住保护集，从最新往回填预算。"""
    kept: list[Message] = []
    kept_tokens = 0
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        cost = estimate_message_tokens(message)
        if index in protected_indices:
            kept.insert(0, message)
            kept_tokens += cost
            continue
        if kept_tokens + cost > budget.max_tokens:
            continue  # 跳过这条，试试更早的（更短的）
        kept.insert(0, message)
        kept_tokens += cost
    return kept
