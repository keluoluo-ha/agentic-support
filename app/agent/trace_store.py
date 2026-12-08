"""Agent 执行轨迹的持久化（MySQL）。

第二阶段目标：让"执行过程可追踪"落到真实存储，而不只是内存里的对象。
- 表 `agent_trace`：每次任务执行一行，存 JSON 形态的完整轨迹；
- 表 `agent_tool_call`：每次工具调用一行，存结构化字段（便于统计工具成功率）。

设计约束：
- 只新增表，不修改现有 5 张业务表；
- 建表走 `create_tables()` 的幂等路径，另有独立迁移脚本 `scripts/migration_s2_agent_trace.sql`；
- 写入失败绝不影响主业务流程（best-effort）。
"""
from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import DateTime, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.agent.state import AgentExecutionState
from app.agent.trace import AgentTrace
from app.db.models import Base
from app.db.session import SessionLocal

logger = logging.getLogger(__name__)


class AgentTraceRecord(Base):
    """一次 Agent 执行的完整轨迹。"""

    __tablename__ = "agent_trace"
    __table_args__ = (
        Index("idx_agent_trace_task_id", "task_id"),
        Index("idx_agent_trace_conversation", "conversation_id"),
        Index("idx_agent_trace_user", "user_id"),
        Index("idx_agent_trace_root", "root_task_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="任务唯一ID")
    conversation_id: Mapped[str | None] = mapped_column(String(255), index=True)
    user_id: Mapped[str | None] = mapped_column(String(255), index=True)
    agent_name: Mapped[str] = mapped_column(String(64), nullable=False, default="CustomerServiceAgent")
    # --- 阶段 5：Multi-Agent 层级 ---
    root_task_id: Mapped[str | None] = mapped_column(String(64), comment="根任务ID（Multi-Agent 聚合用）")
    parent_task_id: Mapped[str | None] = mapped_column(String(64), comment="父级任务ID")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="RUNNING")
    skill_names: Mapped[str | None] = mapped_column(Text, comment="本次加载的Skill，逗号分隔")
    session_role: Mapped[str | None] = mapped_column(String(32), comment="会话角色（visitor/member/developer）")
    step_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tool_call_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tool_error_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    elapsed_ms: Mapped[float] = mapped_column(default=0.0)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    trace_json: Mapped[str] = mapped_column(Text, nullable=False, comment="完整轨迹JSON")
    created_at: Mapped[Any] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP"), comment="创建时间"
    )


class AgentToolCallRecord(Base):
    """单次工具调用记录（结构化，便于统计工具成功率与耗时分布）。"""

    __tablename__ = "agent_tool_call"
    __table_args__ = (
        Index("idx_tool_call_task", "task_id"),
        Index("idx_tool_call_name", "tool_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    tool_call_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    tool_name: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="OK")
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_category: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
    args_summary: Mapped[str | None] = mapped_column(Text)
    result_summary: Mapped[str | None] = mapped_column(Text)
    elapsed_ms: Mapped[float] = mapped_column(default=0.0)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[Any] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP"), comment="创建时间"
    )


class AgentTraceStore:
    """轨迹持久化入口。写入失败只记日志，不影响主流程。"""

    @staticmethod
    def save(trace: AgentTrace, execution: AgentExecutionState | None = None) -> bool:
        try:
            with SessionLocal() as db:
                record = AgentTraceRecord(
                    task_id=trace.task_id,
                    conversation_id=trace.conversation_id,
                    user_id=trace.user_id,
                    agent_name=trace.agent_name,
                    root_task_id=trace.root_task_id or trace.task_id,
                    parent_task_id=trace.parent_task_id,
                    status=trace.status,
                    skill_names=",".join(trace.selected_skills) or None,
                    session_role=trace.session_role,
                    step_count=len(trace.steps),
                    tool_call_count=trace.tool_call_count,
                    tool_error_count=trace.tool_error_count,
                    prompt_tokens=trace.total_prompt_tokens,
                    completion_tokens=trace.total_completion_tokens,
                    total_tokens=trace.total_tokens,
                    elapsed_ms=trace.elapsed_ms,
                    error_code=trace.error_code,
                    error_message=trace.error_message,
                    trace_json=trace.to_json(),
                )
                db.add(record)
                db.flush()

                for step in trace.tool_calls:
                    db.add(AgentToolCallRecord(
                        task_id=trace.task_id,
                        tool_call_id=step.tool_call_id or "",
                        tool_name=step.tool_name or "",
                        status=step.status,
                        error_code=step.error_code,
                        error_category=step.error_category,
                        error_message=step.error_message,
                        args_summary=step.tool_args_summary,
                        result_summary=step.tool_result_summary,
                        elapsed_ms=step.elapsed_ms,
                        attempt=step.attempt,
                    ))
                db.commit()
                return True
        except Exception:
            logger.exception("save agent trace failed task_id=%s", trace.task_id)
            return False

    @staticmethod
    def load(task_id: str) -> dict[str, Any] | None:
        try:
            with SessionLocal() as db:
                row = db.query(AgentTraceRecord).filter_by(task_id=task_id).first()
                if row is None:
                    return None
                return json.loads(row.trace_json)
        except Exception:
            logger.exception("load agent trace failed task_id=%s", task_id)
            return None

    @staticmethod
    def list_by_root(root_task_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """按根任务 ID 列出**所有**层级的轨迹（阶段 5）。

        Multi-Agent 模式下一次用户请求会产生多条轨迹（根 Supervisor + 各级子 Agent）。
        父级先创建、子级后创建，按 id 升序即为调用顺序。

        返回的是**结构化摘要**（不含完整 steps JSON）——
        完整轨迹太大，聚合接口不该把它们全塞进内存。
        """
        try:
            with SessionLocal() as db:
                rows = (
                    db.query(AgentTraceRecord)
                    .filter(AgentTraceRecord.root_task_id == root_task_id)
                    .order_by(AgentTraceRecord.id.asc())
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
                        "step_count": row.step_count,
                        "tool_call_count": row.tool_call_count,
                        "tool_error_count": row.tool_error_count,
                        "total_tokens": row.total_tokens,
                        "elapsed_ms": row.elapsed_ms,
                        "error_code": row.error_code,
                        "created_at": row.created_at.isoformat() if row.created_at else None,
                    }
                    for row in rows
                ]
        except Exception:
            logger.exception("list agent traces by root failed root_task_id=%s", root_task_id)
            return []


def create_trace_tables() -> None:
    """幂等建表（供 create_tables() 调用）。"""
    from app.db.session import engine

    Base.metadata.create_all(bind=engine, tables=[
        AgentTraceRecord.__table__, AgentToolCallRecord.__table__,
    ])
    _ensure_session_role_column()


def _ensure_session_role_column() -> None:
    """给已有的 agent_trace 表补 session_role 列。

    `create_all` 不会给已存在的表加列（只建新表），所以这里做一次幂等 ALTER。
    用 information_schema 判断列是否存在，避免重复 ALTER 报错。
    """
    from sqlalchemy import text

    try:
        with SessionLocal() as db:
            row = db.execute(
                text(
                    "SELECT COUNT(*) FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'agent_trace' "
                    "AND COLUMN_NAME = 'session_role'"
                )
            ).scalar()
            if row:
                return
            db.execute(
                text(
                    "ALTER TABLE agent_trace "
                    "ADD COLUMN session_role VARCHAR(32) NULL COMMENT '会话角色'"
                )
            )
            db.commit()
            logger.info("agent_trace.session_role column added")
    except Exception:  # pragma: no cover - 迁移失败不应阻断服务启动
        logger.exception("add agent_trace.session_role column failed")
