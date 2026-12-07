from typing import Optional
import datetime

from sqlalchemy import DateTime, Index, Integer, String, Text, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

class Base(DeclarativeBase):
    pass


class ChatMessage(Base):
    __tablename__ = 'chat_message'
    __table_args__ = (
        Index('idx_chat_session_id', 'session_id'),
        {'comment': 'AI对话历史记录表'}
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, comment='自增主键')
    session_id: Mapped[str] = mapped_column(String(255), nullable=False, comment='会话唯一ID，区分不同用户对话')
    message: Mapped[str] = mapped_column(Text, nullable=False, comment='LangChain消息JSON字符串')
    created_at: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime, server_default=text('CURRENT_TIMESTAMP'), comment='消息创建时间')


class ProcessedEventLog(Base):
    """已处理事件日志：消费端用 event_id 幂等，重复投递直接跳过。

    与业务键查重（工单号）是两层防线：业务键防"同一工单重复建单"，
    event_id 防"同一条事件重复消费整段逻辑"。
    """
    __tablename__ = 'processed_event_log'

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True, comment='MQ事件幂等键')
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, comment='事件类型')
    processed_at: Mapped[Optional[datetime.datetime]] = mapped_column(DateTime, server_default=text('CURRENT_TIMESTAMP'), comment='处理完成时间')
