"""长期记忆的 ORM 模型（第六阶段 5.2）。

按用户确认的方案：**数据库单独建表**。

分两层（对应任务书"短期记忆 / 长期记忆"）：

- `memory_long_term` —— **情景记忆**：一次会话的关键结论摘要（用户说过什么、
  结论是什么、待办是什么），按 user_id + conversation_id 组织。
- `memory_fact` —— **语义记忆**：从多次会话里沉淀出来的稳定事实
  （如"用户是学生"、"对方是异地"），带置信度与命中次数。

为什么单独建表而不是复用 `chat_message`：
`chat_message` 存的是 LangChain 消息 JSON（原始逐条消息），适合"回放上下文"；
长期记忆存的是**提炼后的结构化结论**，粒度更粗、可独立检索和更新，
两者的查询模式与生命周期都不同，混在一张表会让索引和清理策略都变复杂。

不引入向量库：长期记忆条目数量级是"每人几十条"，用 user_id + 关键词就能定位，
再上向量检索是过度设计。
"""
from __future__ import annotations

import datetime
from typing import Optional

from sqlalchemy import (
    DateTime,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models import Base


class MemoryLongTerm(Base):
    """情景记忆：一次会话的结论摘要。"""

    __tablename__ = "memory_long_term"
    __table_args__ = (
        Index("idx_memory_lt_user", "user_id"),
        Index("idx_memory_lt_conv", "conversation_id"),
        Index("idx_memory_lt_user_created", "user_id", "created_at"),
        {"comment": "长期情景记忆：会话级结论摘要"},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, comment='用户ID')
    conversation_id: Mapped[str] = mapped_column(String(255), nullable=False, comment='会话ID')
    task_id: Mapped[str | None] = mapped_column(String(64), comment='关联的Agent任务ID')

    # 提炼出的内容
    summary: Mapped[str] = mapped_column(Text, nullable=False, default='', comment='会话摘要')
    key_points: Mapped[str | None] = mapped_column(Text, comment='关键点（JSON数组字符串）')
    topics: Mapped[str | None] = mapped_column(Text, comment='涉及的话题标签（逗号分隔）')
    # 2026-12：原 `emotion_tags`（情绪标签）随情感业务一并移除。
    # 数据库物理列保留（不做 DROP COLUMN），但 ORM 不再映射、不再读写。

    # 治理维度
    importance: Mapped[int] = mapped_column(Integer, nullable=False, default=3,
                                             comment='重要度1-5，5为最���要')
    hit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                           comment='被召回次数')
    last_hit_at: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime)

    created_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime, server_default=text('CURRENT_TIMESTAMP')
    )
    updated_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime, server_default=text('CURRENT_TIMESTAMP'), onupdate=datetime.datetime.utcnow
    )


class MemoryFact(Base):
    """语义记忆：跨会话沉淀的稳定事实。"""

    __tablename__ = "memory_fact"
    __table_args__ = (
        Index("idx_memory_fact_user", "user_id"),
        Index("idx_memory_fact_key", "fact_key"),
        {"comment": "长期语义记忆：跨会话的稳定事实"},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, comment='用户ID')

    fact_key: Mapped[str] = mapped_column(String(128), nullable=False, comment='事实键（如occupation）')
    fact_value: Mapped[str] = mapped_column(Text, nullable=False, default='', comment='事实值')
    category: Mapped[str] = mapped_column(String(64), nullable=False, default='general',
                                           comment='分类：profile/preference/relation/goal/general')
    description: Mapped[str | None] = mapped_column(Text, comment='自然语言描述')

    # 治理维度
    confidence: Mapped[int] = mapped_column(Integer, nullable=False, default=50,
                                             comment='置信度0-100')
    hit_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                           comment='被召回次数')
    source: Mapped[str | None] = mapped_column(String(64), comment='来源：llm_extract/manual/rule')

    created_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime, server_default=text('CURRENT_TIMESTAMP')
    )
    updated_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime, server_default=text('CURRENT_TIMESTAMP'), onupdate=datetime.datetime.utcnow
    )
