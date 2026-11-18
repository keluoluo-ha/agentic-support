"""MySQL 聊天历史（LangChain BaseChatMessageHistory）。

第一阶段审查发现本文件有 **P1 Bug**：ORM 模型里表名是 `chat_message`，
但裸 SQL 查的是 `message_store` —— 表名不匹配，**任何调用都会直接报
"table doesn't exist"**。且该类从未被接入 Agent 执行链路。

本版修复：
1. 表名统一为 `chat_message`（与 `app/db/models.py` 的 ORM 一致）；
2. 去掉 `echo=True`（原本会把所有 SQL 打到 stdout，生产环境噪音）；
3. 复用项目统一的 `SessionLocal`，不再自己 `create_engine`（避免连接池重复）；
4. `messages` 属性做缓存，缓存为空时才查库（修正原来的 falsy 判断 bug：
   空列表也会触发查库，等于缓存永不生效）。

保留 LangChain `BaseChatMessageHistory` 接口，可直接挂到 `RunnableWithMessageHistory`。
"""
from __future__ import annotations

import json
import logging
from typing import List

from langchain_core.chat_history import BaseChatMessageHistory
from langchain_core.messages import (
    BaseMessage,
    message_to_dict,
    messages_from_dict,
)
from sqlalchemy import delete, select

from app.db.models import Base, ChatMessage

logger = logging.getLogger(__name__)

# 与 app/db/models.py 的 ChatMessage.__tablename__ 一致
CHAT_MESSAGE_TABLE = "chat_message"


class MySqlChatMemory(BaseChatMessageHistory):
    """基于 MySQL 的聊天历史。"""

    def __init__(self, session_id: str, db_url: str | None = None, *, use_global_session: bool = True):
        """
        参数
            session_id: 会话 ID
            db_url: 数据库 URL。传了就自建引擎（兼容旧用法），
                    没传就复用项目的全局 SessionLocal（推荐）。
            use_global_session: 是否复用全局连接池。
        """
        self.session_id = session_id
        if use_global_session or not db_url:
            from app.db.session import SessionLocal

            self.Session = SessionLocal
            self._owns_engine = False
        else:
            from sqlalchemy import create_engine
            from sqlalchemy.orm import sessionmaker

            self.engine = create_engine(db_url, echo=False)
            Base.metadata.create_all(self.engine)
            self.Session = sessionmaker(bind=self.engine)
            self._owns_engine = True
        # 内存缓存，减少重复查库
        self._cache_messages: List[BaseMessage] = []

    @property
    def messages(self) -> List[BaseMessage]:
        """读取会话历史（带缓存）。"""
        if self._cache_messages:
            return self._cache_messages
        try:
            with self.Session() as db_session:
                stmt = (
                    select(ChatMessage)
                    .where(ChatMessage.session_id == self.session_id)
                    .order_by(ChatMessage.id.asc())
                )
                rows = db_session.scalars(stmt).all()
                msg_dict_list = [json.loads(row.message) for row in rows]
            self._cache_messages = messages_from_dict(msg_dict_list)
            return self._cache_messages
        except Exception:
            logger.exception("load chat memory failed session_id=%s", self.session_id)
            return []

    def add_message(self, message: BaseMessage) -> None:
        """追加一条消息。"""
        self._cache_messages.append(message)
        msg_json = json.dumps(message_to_dict(message), ensure_ascii=False)
        try:
            with self.Session() as db_session:
                db_session.add(
                    ChatMessage(session_id=self.session_id, message=msg_json)
                )
                db_session.commit()
        except Exception:
            logger.exception("add chat message failed session_id=%s", self.session_id)
            raise

    def add_messages(self, messages: List[BaseMessage]) -> None:
        for message in messages:
            self.add_message(message)

    def clear(self) -> None:
        """清空当前会话所有对话记录。"""
        self._cache_messages.clear()
        try:
            with self.Session() as db_session:
                db_session.execute(
                    delete(ChatMessage).where(ChatMessage.session_id == self.session_id)
                )
                db_session.commit()
        except Exception:
            logger.exception("clear chat memory failed session_id=%s", self.session_id)
            raise

    def __len__(self) -> int:
        return len(self.messages)
