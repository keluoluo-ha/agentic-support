"""Agent 任务状态持久化（第三阶段 5.2）。

任务状态：CREATED -> RUNNING -> SUCCESS / FAILED / CANCELLED。

复用现有 MySQL（不引入 Redis——项目本身就没有 Redis 依赖，
任务书明确要求"如果当前已有 Redis 或 MySQL 状态管理，优先复用"）。

表 `agent_task`：一行一个任务，记录状态、时间、token、错误。
写入是 best-effort，失败不影响主流程。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

from sqlalchemy import DateTime, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models import Base
from app.db.session import SessionLocal

logger = logging.getLogger(__name__)

# 任务状态取值
STATUS_CREATED = "CREATED"
STATUS_RUNNING = "RUNNING"
STATUS_SUCCESS = "SUCCESS"
STATUS_FAILED = "FAILED"
STATUS_CANCELLED = "CANCELLED"


class AgentTask(Base):
    """一次 Agent 任务的持久化状态。"""

    __tablename__ = "agent_task"
    __table_args__ = (
        Index("idx_agent_task_conversation", "conversation_id"),
        Index("idx_agent_task_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, comment="任务唯一ID")
    conversation_id: Mapped[str | None] = mapped_column(String(255))
    user_id: Mapped[str | None] = mapped_column(String(255))
    agent_name: Mapped[str] = mapped_column(String(64), nullable=False, default="CustomerServiceAgent")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=STATUS_CREATED)
    current_step: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    elapsed_ms: Mapped[float] = mapped_column(default=0.0)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    result_summary: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[Any] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP"), comment="创建时间"
    )
    updated_at: Mapped[Any] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP"),
        onupdate=text("CURRENT_TIMESTAMP"), comment="更新时间"
    )


class AgentTaskStore:
    """任务状态读写。"""

    @staticmethod
    def create(task_id: str, **fields: Any) -> bool:
        try:
            with SessionLocal() as db:
                db.add(AgentTask(task_id=task_id, **fields))
                db.commit()
                return True
        except Exception:
            logger.exception("create agent task failed task_id=%s", task_id)
            return False

    @staticmethod
    def update(task_id: str, **fields: Any) -> bool:
        try:
            with SessionLocal() as db:
                row = db.query(AgentTask).filter_by(task_id=task_id).first()
                if row is None:
                    db.add(AgentTask(task_id=task_id, **fields))
                else:
                    for key, value in fields.items():
                        if hasattr(row, key):
                            setattr(row, key, value)
                db.commit()
                return True
        except Exception:
            logger.exception("update agent task failed task_id=%s", task_id)
            return False

    @staticmethod
    def get(task_id: str) -> dict[str, Any] | None:
        try:
            with SessionLocal() as db:
                row = db.query(AgentTask).filter_by(task_id=task_id).first()
                if row is None:
                    return None
                return {
                    "task_id": row.task_id,
                    "conversation_id": row.conversation_id,
                    "user_id": row.user_id,
                    "agent_name": row.agent_name,
                    "status": row.status,
                    "current_step": row.current_step,
                    "total_tokens": row.total_tokens,
                    "elapsed_ms": row.elapsed_ms,
                    "error_code": row.error_code,
                    "error_message": row.error_message,
                    "created_at": row.created_at.isoformat() if row.created_at else None,
                }
        except Exception:
            logger.exception("get agent task failed task_id=%s", task_id)
            return None

    @staticmethod
    def list_tasks(user_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        try:
            with SessionLocal() as db:
                query = db.query(AgentTask).order_by(AgentTask.id.desc())
                if user_id:
                    query = query.filter(AgentTask.user_id == user_id)
                rows = query.limit(limit).all()
                return [
                    {
                        "task_id": row.task_id,
                        "status": row.status,
                        "current_step": row.current_step,
                        "total_tokens": row.total_tokens,
                        "elapsed_ms": row.elapsed_ms,
                        "error_code": row.error_code,
                        "created_at": row.created_at.isoformat() if row.created_at else None,
                    }
                    for row in rows
                ]
        except Exception:
            logger.exception("list agent tasks failed")
            return []


def create_task_tables() -> None:
    """幂等建表。"""
    Base.metadata.create_all(bind=SessionLocal.get_bind(), tables=[AgentTask.__table__])
