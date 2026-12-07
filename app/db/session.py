from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import DATABASE_URL
from app.db.models import Base

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def create_tables() -> None:
    """幂等建表。

    会包含：
    - app/db/models.py 里的业务表（chat_message / processed_event_log）；
    - app/agent/trace_store.py 里的轨迹表（agent_trace / agent_tool_call）；
    - app/agent/task_store.py 里的任务表（agent_task）；
    - app/memory/models.py 里的长期记忆表；
    - app/ports/audit.py 里的业务审计表（business_audit_log，阶段 4.6）。

    注意：这里 import 放在函数内，避免 app.db.session -> app.agent.* -> app.db.session
    的循环导入。
    """
    Base.metadata.create_all(bind=engine)
    try:
        from app.agent.task_store import AgentTask
        from app.agent.trace_store import (
            AgentToolCallRecord,
            AgentTraceRecord,
            create_trace_tables,
        )
        from app.memory.models import MemoryFact, MemoryLongTerm
        from app.ports.audit import BusinessAuditLog

        AgentTraceRecord.__table__.create(bind=engine, checkfirst=True)
        AgentToolCallRecord.__table__.create(bind=engine, checkfirst=True)
        AgentTask.__table__.create(bind=engine, checkfirst=True)
        # 长期记忆表（第六阶段 5.2）
        MemoryLongTerm.__table__.create(bind=engine, checkfirst=True)
        MemoryFact.__table__.create(bind=engine, checkfirst=True)
        # 业务审计表（阶段 4.6）
        BusinessAuditLog.__table__.create(bind=engine, checkfirst=True)
        # 幂等补列（create_all 不会给已存在的表加列）
        create_trace_tables()
    except Exception:  # pragma: no cover - 建表失败不应阻断服务启动
        import logging

        logging.getLogger(__name__).exception("create agent trace/task tables failed")
