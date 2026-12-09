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
        Index("idx_agent_task_root", "root_task_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, comment="任务唯一ID")
    conversation_id: Mapped[str | None] = mapped_column(String(255))
    user_id: Mapped[str | None] = mapped_column(String(255))
    agent_name: Mapped[str] = mapped_column(String(64), nullable=False, default="CustomerServiceAgent")
    # --- 阶段 5：Multi-Agent 层级 ---
    # root_task_id：根任务 ID。Single Agent 模式 == task_id；
    # Multi 模式下所有层级共享同一个值 —— 按根任务聚合轨迹时用它。
    root_task_id: Mapped[str | None] = mapped_column(String(64), comment="根任务ID（Multi-Agent 聚合用）")
    # parent_task_id：父级任务 ID（根任务为 NULL）。
    parent_task_id: Mapped[str | None] = mapped_column(String(64), comment="父级任务ID")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=STATUS_CREATED)
    current_step: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    elapsed_ms: Mapped[float] = mapped_column(default=0.0)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    result_summary: Mapped[str | None] = mapped_column(Text)
    # --- 阶段 9/10：Multi-Agent 计划快照 ---
    # 阶段 9 的 `migration_s9_multi_plan.sql` 已经加了这些列，
    # 但 Python 侧一直没接 —— 计划快照只存在进程内的 run_state_store 里，
    # 多进程部署下换个 worker 就读不到了（阶段 10.3 补上）。
    plan_status: Mapped[str | None] = mapped_column(
        String(32), comment="计划状态（RUNNING/WAITING/DONE/FAILED）"
    )
    plan_version: Mapped[int | None] = mapped_column(
        Integer, comment="计划版本号（每次修订 +1）"
    )
    plan_json: Mapped[str | None] = mapped_column(
        Text, comment="计划快照JSON（WAITING续跑时用于恢复）"
    )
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
                    "root_task_id": row.root_task_id,
                    "parent_task_id": row.parent_task_id,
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
    def list_by_root(root_task_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """按根任务 ID 列出**所有**层级的任务（阶段 5）。

        Multi-Agent 模式下一次用户请求会产生多条任务记录（根 + 各级子 Agent）。
        父级任务先创建、子任务后创建，所以按 id 升序返回即为**调用顺序**。
        """
        try:
            with SessionLocal() as db:
                rows = (
                    db.query(AgentTask)
                    .filter(AgentTask.root_task_id == root_task_id)
                    .order_by(AgentTask.id.asc())
                    .limit(limit)
                    .all()
                )
                return [
                    {
                        "task_id": row.task_id,
                        "agent_name": row.agent_name,
                        "root_task_id": row.root_task_id,
                        "parent_task_id": row.parent_task_id,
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
            logger.exception("list agent tasks by root failed root_task_id=%s", root_task_id)
            return []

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
    """幂等建表 + 补列。"""
    from app.db.session import engine

    Base.metadata.create_all(bind=engine, tables=[AgentTask.__table__])
    _ensure_plan_columns()


def _ensure_plan_columns() -> None:
    """给已有的 `agent_task` 表补阶段 9/10 的计划快照列。

    为什么需要
    ----------
    `create_all` **只建新表，不会给已存在的表加列**。
    `scripts/migration_s9_multi_plan.sql` 已经加了 `plan_status` /
    `plan_version` / `plan_json` 三列，但：
    - 没跑过迁移脚本的库没有这三列；
    - 跑过迁移脚本的库，Python 侧现在才开始用它们。

    两种情况都要能正常写库，所以这里做一次幂等 ALTER ——
    用 `information_schema` 判断列是否存在，避免重复 ALTER 报错。

    与 `trace_store._ensure_session_role_column` 同一套路。
    """
    from sqlalchemy import text

    columns = {
        "plan_status": "VARCHAR(32) NULL COMMENT '计划状态（RUNNING/WAITING/DONE/FAILED）'",
        "plan_version": "INT NULL COMMENT '计划版本号（每次修订 +1）'",
        "plan_json": "MEDIUMTEXT NULL COMMENT '计划快照JSON（WAITING续跑时用于恢复）'",
    }
    try:
        with SessionLocal() as db:
            for name, ddl in columns.items():
                exists = db.execute(
                    text(
                        "SELECT COUNT(*) FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'agent_task' "
                        "AND COLUMN_NAME = :name"
                    ),
                    {"name": name},
                ).scalar()
                if exists:
                    continue
                db.execute(text(f"ALTER TABLE agent_task ADD COLUMN {name} {ddl}"))
                logger.info("agent_task.%s column added", name)
            db.commit()
    except Exception:  # pragma: no cover - 迁移失败不应阻断服务启动
        logger.exception("add agent_task plan columns failed")
