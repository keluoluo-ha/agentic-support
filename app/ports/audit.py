"""业务审计（阶段 4.6）。

`business_audit_log` 记录**每一次业务数据访问**：
谁（user_id）、在哪个任务里（task_id）、调了哪个工具、查了什么、结果如何。

与 `agent_trace` 的分工
----------------------
| | `agent_trace` | `business_audit_log` |
|---|---|---|
| 记录什么 | Agent 的**决策过程** | **业务数据的访问行为** |
| 面向谁 | 排查 Agent 行为 | 审计"谁查了谁的订单" |
| 保留期 | 短（调试用） | 长（合规用） |

阶段 5 的业务事件（`TICKET_CREATED` 等）会存到 Trace，与本表**分开** ——
Trace 是 Agent 的运行轨迹，本表是对外可审计的业务日志。

设计约束：**写入失败绝不影响主流程**。

审计写失败时，用户的问题必须还能正常被回答 —— 审计是辅助手段，
不是主链路的一环。真出问题要有日志，但不能因此让客服挂掉。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models import Base
from app.db.session import SessionLocal

logger = logging.getLogger(__name__)


class BusinessAuditLog(Base):
    """业务数据访问审计。"""

    __tablename__ = "business_audit_log"
    __table_args__ = (
        Index("idx_biz_audit_user", "user_id"),
        Index("idx_biz_audit_task", "task_id"),
        Index("idx_biz_audit_tool", "tool_name"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str | None] = mapped_column(String(64), index=True, comment="任务ID")
    root_task_id: Mapped[str | None] = mapped_column(String(64), comment="根任务ID")
    conversation_id: Mapped[str | None] = mapped_column(String(255))
    user_id: Mapped[str | None] = mapped_column(String(255), comment="操作用户ID")
    role: Mapped[str | None] = mapped_column(String(32), comment="会话角色")
    tool_name: Mapped[str] = mapped_column(String(64), nullable=False, comment="工具名")
    action: Mapped[str | None] = mapped_column(String(64), comment="业务动作")
    target: Mapped[str | None] = mapped_column(String(255), comment="操作对象（订单号/商品ID等）")
    ok: Mapped[bool] = mapped_column(Integer, nullable=False, default=1, comment="是否成功")
    error_code: Mapped[str | None] = mapped_column(String(64))
    duration_ms: Mapped[float | None] = mapped_column(default=None, comment="耗时（毫秒）")
    detail_json: Mapped[str | None] = mapped_column(Text, comment="补充信息（JSON）")
    # 阶段 7：确认凭据 ID。
    #
    # 任务书 7.4：「审计记录必须包含确认凭据的 ID」。
    #
    # 为什么单独一列而不是只放 detail_json：
    # 审计查询里最常见的一个问题是"某张确认凭据对应了哪些操作" ——
    # 那是**按凭据聚合**的查询，需要能索引。埋在 JSON 里就只能全表扫。
    confirmation_token: Mapped[str | None] = mapped_column(
        String(64), index=True, comment="确认凭据ID（写操作必填）",
    )
    created_at: Mapped[Any] = mapped_column(
        DateTime, server_default=text("CURRENT_TIMESTAMP"), comment="创建时间"
    )


class MySQLAuditAdapter:
    """把审计写入 MySQL。"""

    def record(self, event: dict[str, Any]) -> bool:
        """写一条审计记录。**永不抛异常** —— 失败只记日志。"""
        try:
            detail = event.get("detail")
            detail_json = json.dumps(detail, ensure_ascii=False) if detail else None
            with SessionLocal() as db:
                db.add(
                    BusinessAuditLog(
                        task_id=event.get("task_id"),
                        root_task_id=event.get("root_task_id"),
                        conversation_id=event.get("conversation_id"),
                        user_id=event.get("user_id"),
                        role=event.get("role"),
                        tool_name=event.get("tool_name", "unknown"),
                        action=event.get("action"),
                        target=event.get("target"),
                        ok=1 if event.get("ok") else 0,
                        error_code=event.get("error_code"),
                        duration_ms=event.get("duration_ms"),
                        detail_json=detail_json,
                        confirmation_token=event.get("confirmation_token"),
                    )
                )
                db.commit()
            return True
        except Exception:
            # 审计写失败不能影响主流程 —— 只记日志
            logger.exception(
                "business audit write failed tool=%s user_id=%s",
                event.get("tool_name"),
                event.get("user_id"),
            )
            return False


class MemoryAuditAdapter:
    """内存审计（测试与离线联调用）。"""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def record(self, event: dict[str, Any]) -> bool:
        entry = dict(event)
        entry.setdefault("created_at", datetime.now().isoformat(timespec="seconds"))
        self.events.append(entry)
        return True

    def clear(self) -> None:
        self.events.clear()

    def list(self) -> list[dict[str, Any]]:
        return list(self.events)


def create_audit_tables() -> None:
    """幂等建表 + 补列（阶段 10）。"""
    from app.db.session import engine

    BusinessAuditLog.__table__.create(bind=engine, checkfirst=True)
    _ensure_confirmation_token_column()


def _ensure_confirmation_token_column() -> None:
    """给已有的 `business_audit_log` 表补 `confirmation_token` 列。

    为什么需要
    ----------
    阶段 7 加了这一列（`scripts/migration_s7_write_confirmation.sql`），
    但 `create_all` **只建新表、不给已存在的表加列**。
    没跑过迁移脚本的库，写审计就会因"未知列"失败 ——
    而审计失败会连带影响写操作的正常执行。

    用 `information_schema` 判断列是否存在，保证幂等。
    """
    from sqlalchemy import text

    try:
        with SessionLocal() as db:
            exists = db.execute(
                text(
                    "SELECT COUNT(*) FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'business_audit_log' "
                    "AND COLUMN_NAME = 'confirmation_token'"
                )
            ).scalar()
            if exists:
                return
            db.execute(
                text(
                    "ALTER TABLE business_audit_log "
                    "ADD COLUMN confirmation_token VARCHAR(64) NULL "
                    "COMMENT '确认凭据ID（写操作必填）'"
                )
            )
            db.execute(
                text(
                    "CREATE INDEX idx_biz_audit_token ON business_audit_log (confirmation_token)"
                )
            )
            db.commit()
            logger.info("business_audit_log.confirmation_token column added")
    except Exception:  # pragma: no cover - 迁移失败不应阻断服务启动
        logger.exception("add business_audit_log.confirmation_token column failed")


# ---------------------------------------------------------------------------
# 全局审计入口
# ---------------------------------------------------------------------------

_audit_adapter = None


def get_audit_adapter():
    """获取全局审计适配器（默认写 MySQL）。"""
    global _audit_adapter
    if _audit_adapter is None:
        _audit_adapter = MySQLAuditAdapter()
    return _audit_adapter


def set_audit_adapter(adapter) -> None:
    """替换审计适配器（测试注入）。"""
    global _audit_adapter
    _audit_adapter = adapter


def record_audit(
    *,
    tool_name: str,
    ok: bool,
    action: str | None = None,
    target: str | None = None,
    error_code: str | None = None,
    duration_ms: float | None = None,
    detail: Any = None,
    **extra: Any,
) -> bool:
    """写一条业务审计（便捷入口）。

    自动从 `RequestContext` 取 user_id / task_id 等字段 ——
    调用方不需要手工传，审计信息就不会漏。
    """
    from app.ports.request_context import get_request_context

    ctx = get_request_context()
    event: dict[str, Any] = {
        "tool_name": tool_name,
        "ok": ok,
        "action": action,
        "target": target,
        "error_code": error_code,
        "duration_ms": duration_ms,
        "detail": detail,
    }
    if ctx is not None:
        event.update(
            task_id=ctx.task_id,
            root_task_id=ctx.root_task_id,
            conversation_id=ctx.conversation_id,
            user_id=ctx.user_id,
            role=ctx.role,
        )
    event.update(extra)
    return get_audit_adapter().record(event)
