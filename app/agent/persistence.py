"""阶段 10.3：多进程持久化（MySQL 实现）。

要解决的问题
------------
阶段 9 的续跑依赖 `run_state_store`（进程内字典），
阶段 7 的确认凭据依赖 `ConfirmationService`（进程内字典），
阶段 3 的检查点依赖 `checkpoint_store`（进程内字典）。

**三处都是进程内的** —— 多进程部署下：
- 请求落到 B 进程，用户点"续跑"也是 B 进程，A 进程的快照找不到；
- A 进程申请的确认凭据，B 进程查不到 -> 用户点了确认却说"凭据无效"；
- A 进程记的检查点，B 进程看不到 -> 已完成的写操作会被**重复执行**。

最后一条最危险：写操作重复执行 = 重复扣款、重复取消。

本模块提供三个 MySQL 实现：

| 实现 | 替代 |
|---|---|
| `MySqlAgentRunStateStore` | `InMemoryAgentRunStateStore` |
| `MySqlCheckpointStore` | `CheckpointStore`（内存版） |
| `MySqlConfirmationStore` | `ConfirmationService` 的进程内字典 |

设计原则
--------
1. **写操作永不静默降级** —— DB 写失败必须抛异常或明确标记，
   绝不能"看起来存上了"。检查点写失败会导致重复执行副作用，
   那比重跑一次更糟。
2. **读操作可以降级** —— 读不到就当没有（配合调用方的处理）。
3. **保留内存实现作为默认** —— 本地开发和测试不需要 DB。

表
--
新建三张表（`scripts/migration_s10_runtime_state.sql`）：
- `agent_run_state` —— 续跑快照（含计划快照）
- `agent_checkpoint` —— 工具调用检查点
- `agent_confirmation` —— 确认凭据
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

from sqlalchemy import Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models import Base

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 表模型
# ---------------------------------------------------------------------------


class AgentRunStateRecord(Base):
    """Agent 运行态快照（续跑用）。"""

    __tablename__ = "agent_run_state"
    __table_args__ = (
        Index("idx_run_state_user", "user_id"),
        Index("idx_run_state_task", "task_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(64), unique=True, comment="运行ID")
    chat_id: Mapped[str | None] = mapped_column(String(255))
    user_id: Mapped[str | None] = mapped_column(String(255))
    task_id: Mapped[str | None] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(32), default="IDLE")
    steps: Mapped[int] = mapped_column(Integer, default=0)
    memory_json: Mapped[str | None] = mapped_column(Text, comment="对话记忆JSON")
    pending_tool_calls_json: Mapped[str | None] = mapped_column(Text)
    execution_json: Mapped[str | None] = mapped_column(Text, comment="执行状态JSON")
    trace_json: Mapped[str | None] = mapped_column(Text, comment="轨迹+计划快照JSON")
    created_at: Mapped[float] = mapped_column(default=0.0)
    updated_at: Mapped[float] = mapped_column(default=0.0)


class AgentCheckpointRecord(Base):
    """工具调用检查点。"""

    __tablename__ = "agent_checkpoint"
    __table_args__ = (
        Index("idx_checkpoint_task", "task_id"),
        Index("idx_checkpoint_fingerprint", "fingerprint"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), comment="任务ID")
    step_id: Mapped[str] = mapped_column(String(64), default="")
    tool_call_id: Mapped[str] = mapped_column(String(64), default="")
    tool_name: Mapped[str] = mapped_column(String(64))
    fingerprint: Mapped[str] = mapped_column(String(64), comment="参数指纹")
    args_summary: Mapped[str | None] = mapped_column(Text)
    result_summary: Mapped[str | None] = mapped_column(Text)
    result_text: Mapped[str | None] = mapped_column(Text, comment="完整结果（恢复时重新注入）")
    elapsed_ms: Mapped[float] = mapped_column(default=0.0)
    completed_at: Mapped[float] = mapped_column(default=0.0)


class AgentConfirmationRecord(Base):
    """写操作确认凭据。"""

    __tablename__ = "agent_confirmation"
    __table_args__ = (
        Index("idx_confirmation_user", "user_id"),
        Index("idx_confirmation_action", "action"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token: Mapped[str] = mapped_column(String(64), unique=True, comment="凭据ID")
    user_id: Mapped[str | None] = mapped_column(String(255), comment="绑定的用户")
    action: Mapped[str] = mapped_column(String(64), comment="业务动作")
    target: Mapped[str | None] = mapped_column(String(255), comment="操作对象")
    params_digest: Mapped[str | None] = mapped_column(String(64), comment="参数摘要（防篡改）")
    params_summary: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(32), default="PENDING")
    task_id: Mapped[str | None] = mapped_column(String(64))
    root_task_id: Mapped[str | None] = mapped_column(String(64))
    conversation_id: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[float] = mapped_column(default=0.0)
    expires_at: Mapped[float] = mapped_column(default=0.0)
    confirmed_at: Mapped[float | None] = mapped_column(default=None)
    consumed_at: Mapped[float | None] = mapped_column(default=None)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _dumps(value: Any) -> str | None:
    """序列化为 JSON（失败返回 None，不抛）。"""
    if value is None:
        return None
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return None


import os
import threading

from app.agent.checkpoint import CheckpointStore

_storage_lock = threading.RLock()
_run_state_store = None
_checkpoint_store = None
_confirmation_service = None


def storage_backend() -> str:
    """明确选择进程内或 MySQL 实现。

    使用 `STORAGE_BACKEND=mysql` 才启用多进程持久化，避免环境配置缺失时
    悄悄连接数据库或让部署人员误以为已启用共享存储。
    """
    return os.getenv("STORAGE_BACKEND", "memory").strip().lower()


def get_run_state_store():
    """获取应用级运行态存储。"""
    global _run_state_store
    with _storage_lock:
        if _run_state_store is None:
            if storage_backend() == "mysql":
                from app.agent.run_state_store import MySqlAgentRunStateStore

                _run_state_store = MySqlAgentRunStateStore()
            else:
                from app.agent.run_state_store import InMemoryAgentRunStateStore

                _run_state_store = InMemoryAgentRunStateStore()
        return _run_state_store


def get_checkpoint_store():
    """获取应用级检查点存储。"""
    global _checkpoint_store
    with _storage_lock:
        if _checkpoint_store is None:
            if storage_backend() == "mysql":
                _checkpoint_store = MySqlCheckpointStore()
            else:
                from app.agent.checkpoint import checkpoint_store

                _checkpoint_store = checkpoint_store
        return _checkpoint_store


def get_runtime_confirmation_service():
    """获取应用级确认服务。"""
    global _confirmation_service
    with _storage_lock:
        if _confirmation_service is None:
            from app.ports.confirmation import ConfirmationService

            if storage_backend() == "mysql":
                _confirmation_service = ConfirmationService(
                    store=MySqlConfirmationStore()
                )
            else:
                _confirmation_service = ConfirmationService()
        return _confirmation_service


def reset_storage_singletons() -> None:
    """测试/配置变更用：重置 selector 缓存。"""
    global _run_state_store, _checkpoint_store, _confirmation_service
    with _storage_lock:
        _run_state_store = None
        _checkpoint_store = None
        _confirmation_service = None



# ---------------------------------------------------------------------------
# MySQL 版运行态存储
# ---------------------------------------------------------------------------


def build_run_state_store(kind: str = "memory"):
    """按名字构造运行态存储。

    `kind`
        - `memory` —— 进程内（默认，本地开发 / 测试）；
        - `mysql` —— MySQL（多副本部署）。

    故意做成**显式选择**而不是自动探测：
    自动探测会在开发机误连生产库，或者在生产环境静默退回内存版 ——
    后者会让"多副本部署"这个假设悄悄失效。
    """
    if kind == "mysql":
        from app.agent.run_state_store import MySqlAgentRunStateStore

        return MySqlAgentRunStateStore()
    from app.agent.run_state_store import InMemoryAgentRunStateStore

    return InMemoryAgentRunStateStore()


# ---------------------------------------------------------------------------
# MySQL 版检查点存储
# ---------------------------------------------------------------------------


class MySqlCheckpointStore:
    """MySQL 版检查点存储（阶段 10.3）。

    为什么最需要它
    --------------
    检查点的作用是"避免重复执行已完成的工具"。
    进程内版本在多副本下**完全失效**：
    worker A 执行了"取消订单"并记了检查点，
    worker B 接手同一任务时看不到检查点 -> **又取消一次**。

    写操作的重复执行是真实的业务损失（重复退款、重复取消）。

    失败策略
    --------
    **写失败抛异常**。检查点写失败却假装成功 = 下次会重复执行副作用 ——
    这比"不写检查点"更危险，所以宁可让任务失败。
    """

    def save(self, checkpoint: Any) -> None:
        from app.agent.persistence import AgentCheckpointRecord
        from app.db.session import SessionLocal

        with SessionLocal() as db:
            db.add(
                AgentCheckpointRecord(
                    task_id=checkpoint.task_id,
                    step_id=checkpoint.step_id,
                    tool_call_id=checkpoint.tool_call_id,
                    tool_name=checkpoint.tool_name,
                    fingerprint=checkpoint.fingerprint,
                    args_summary=checkpoint.args_summary,
                    result_summary=checkpoint.result_summary,
                    result_text=checkpoint.result_text,
                    elapsed_ms=checkpoint.elapsed_ms,
                    completed_at=checkpoint.completed_at,
                )
            )
            db.commit()

    def load(self, task_id: str) -> list[Any]:
        """按顺序取回该任务的全部检查点。"""
        try:
            from sqlalchemy import select

            from app.agent.checkpoint import Checkpoint
            from app.agent.persistence import AgentCheckpointRecord
            from app.db.session import SessionLocal

            with SessionLocal() as db:
                rows = db.scalars(
                    select(AgentCheckpointRecord)
                    .where(AgentCheckpointRecord.task_id == task_id)
                    .order_by(AgentCheckpointRecord.id.asc())
                ).all()
                return [
                    Checkpoint(
                        task_id=r.task_id,
                        step_id=r.step_id or "",
                        tool_call_id=r.tool_call_id or "",
                        tool_name=r.tool_name,
                        fingerprint=r.fingerprint,
                        args_summary=r.args_summary or "",
                        result_summary=r.result_summary or "",
                        result_text=r.result_text or "",
                        elapsed_ms=float(r.elapsed_ms or 0.0),
                        completed_at=float(r.completed_at or 0.0),
                    )
                    for r in rows
                ]
        except Exception:
            logger.warning(
                "checkpoint db read failed task_id=%s", task_id, exc_info=True
            )
            return []

    def find(self, task_id: str, fingerprint: str) -> Any | None:
        """按指纹找最近一个匹配的检查点。

        倒序取第一条 —— 与内存版"从后往前找"的语义一致（取最近的）。
        """
        try:
            from sqlalchemy import select

            from app.agent.checkpoint import Checkpoint
            from app.agent.persistence import AgentCheckpointRecord
            from app.db.session import SessionLocal

            with SessionLocal() as db:
                row = db.scalar(
                    select(AgentCheckpointRecord)
                    .where(
                        AgentCheckpointRecord.task_id == task_id,
                        AgentCheckpointRecord.fingerprint == fingerprint,
                    )
                    .order_by(AgentCheckpointRecord.id.desc())
                    .limit(1)
                )
                if row is None:
                    return None
                return Checkpoint(
                    task_id=row.task_id,
                    step_id=row.step_id or "",
                    tool_call_id=row.tool_call_id or "",
                    tool_name=row.tool_name,
                    fingerprint=row.fingerprint,
                    args_summary=row.args_summary or "",
                    result_summary=row.result_summary or "",
                    result_text=row.result_text or "",
                    elapsed_ms=float(row.elapsed_ms or 0.0),
                    completed_at=float(row.completed_at or 0.0),
                )
        except Exception:
            logger.warning(
                "checkpoint db find failed task_id=%s", task_id, exc_info=True
            )
            return None

    def completed_tool_names(self, task_id: str) -> list[str]:
        return [c.tool_name for c in self.load(task_id)]

    def clear(self, task_id: str) -> None:
        try:
            from sqlalchemy import delete

            from app.agent.persistence import AgentCheckpointRecord
            from app.db.session import SessionLocal

            with SessionLocal() as db:
                db.execute(
                    delete(AgentCheckpointRecord).where(
                        AgentCheckpointRecord.task_id == task_id
                    )
                )
                db.commit()
        except Exception:
            logger.warning(
                "checkpoint db clear failed task_id=%s", task_id, exc_info=True
            )


# ---------------------------------------------------------------------------
# MySQL 版确认凭据存储
# ---------------------------------------------------------------------------


class MySqlConfirmationStore:
    """MySQL 版确认凭据存储（阶段 10.3）。

    解决什么
    --------
    进程内版本在多副本下**确认直接失效**：
    worker A 发起写操作并生成凭据，用户点确认落到 worker B，
    B 查不到 -> "凭据不存在"。用户看着"确认"按钮点了却报错。

    一次性消费的保证
    ----------------
    凭据的消费（`CONSUMED`）必须**原子** ——
    两个 worker 同时拿到同一个凭据，只能有一个消费成功。

    实现：用带状态条件的 UPDATE（乐观锁）：
    ``UPDATE ... SET status='CONSUMED' WHERE token=? AND status='CONFIRMED'``
    受影响行数为 1 才算消费成功。

    这比"先查后写"安全：先查后写有竞态窗口，
    两个 worker 可能都查到 CONFIRMED 然后都写入。
    """

    def __init__(self) -> None:
        self._fallback: dict[str, Any] = {}

    # -- 写 -----------------------------------------------------------------
    def save(self, credential: Any) -> None:
        """保存凭据（新增或按 token 更新）。"""
        from sqlalchemy import select

        from app.agent.persistence import AgentConfirmationRecord
        from app.db.session import SessionLocal

        with SessionLocal() as db:
            row = db.scalar(
                select(AgentConfirmationRecord).where(
                    AgentConfirmationRecord.token == credential.token
                )
            )
            if row is None:
                row = AgentConfirmationRecord(token=credential.token)
                db.add(row)
            row.user_id = credential.user_id
            row.action = credential.action
            row.target = credential.target
            row.params_digest = credential.params_digest
            row.params_summary = credential.params_summary
            row.status = str(credential.status)
            row.task_id = credential.task_id
            row.root_task_id = credential.root_task_id
            row.conversation_id = credential.conversation_id
            row.created_at = credential.created_at
            row.expires_at = credential.expires_at
            row.confirmed_at = credential.confirmed_at
            row.consumed_at = credential.consumed_at
            db.commit()

    def consume_atomic(self, token: str) -> bool:
        """原子地标记凭据为已消费。成功返回 True。

        用带状态条件的 UPDATE 实现 —— 两个 worker 同时调用时只有一个成功。
        """
        from sqlalchemy import update

        from app.agent.persistence import AgentConfirmationRecord
        from app.db.session import SessionLocal

        with SessionLocal() as db:
            result = db.execute(
                update(AgentConfirmationRecord)
                .where(
                    AgentConfirmationRecord.token == token,
                    AgentConfirmationRecord.status == "CONFIRMED",
                )
                .values(status="CONSUMED", consumed_at=time.time())
            )
            db.commit()
            return result.rowcount == 1

    def set_status(self, token: str, status: str, **fields: Any) -> None:
        """更新凭据状态（确认 / 拒绝 / 过期）。"""
        from sqlalchemy import select

        from app.agent.persistence import AgentConfirmationRecord
        from app.db.session import SessionLocal

        with SessionLocal() as db:
            row = db.scalar(
                select(AgentConfirmationRecord).where(
                    AgentConfirmationRecord.token == token
                )
            )
            if row is None:
                return
            row.status = status
            for key, value in fields.items():
                if hasattr(row, key):
                    setattr(row, key, value)
            db.commit()

    # -- 读 -----------------------------------------------------------------
    def get(self, token: str) -> Any | None:
        try:
            from sqlalchemy import select

            from app.agent.persistence import AgentConfirmationRecord
            from app.db.session import SessionLocal
            from app.ports.confirmation import ConfirmationCredential, ConfirmationStatus

            with SessionLocal() as db:
                row = db.scalar(
                    select(AgentConfirmationRecord).where(
                        AgentConfirmationRecord.token == token
                    )
                )
                if row is None:
                    return None
                try:
                    status = ConfirmationStatus(str(row.status))
                except ValueError:
                    status = ConfirmationStatus.PENDING
                return ConfirmationCredential(
                    token=row.token,
                    user_id=row.user_id or "",
                    action=row.action,
                    target=row.target or "",
                    params_digest=row.params_digest or "",
                    params_summary=row.params_summary or "",
                    task_id=row.task_id,
                    root_task_id=row.root_task_id,
                    conversation_id=row.conversation_id,
                    created_at=float(row.created_at or 0.0),
                    expires_at=float(row.expires_at or 0.0),
                    status=status,
                    confirmed_at=row.confirmed_at,
                    consumed_at=row.consumed_at,
                )
        except Exception:
            logger.warning("confirmation db read failed token=%s", token[:8], exc_info=True)
            return None

    def purge_expired(self, now: float | None = None) -> int:
        """清理过期凭据，返回清理数量。"""
        current = now if now is not None else time.time()
        try:
            from sqlalchemy import delete

            from app.agent.persistence import AgentConfirmationRecord
            from app.db.session import SessionLocal

            with SessionLocal() as db:
                result = db.execute(
                    delete(AgentConfirmationRecord).where(
                        AgentConfirmationRecord.expires_at < current
                    )
                )
                db.commit()
                return int(result.rowcount or 0)
        except Exception:
            logger.warning("confirmation purge failed", exc_info=True)
            return 0
