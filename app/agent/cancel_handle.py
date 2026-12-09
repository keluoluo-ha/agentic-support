"""取消句柄：跨进程的取消标记（阶段 10.3）。

问题
----
原来的取消是**纯进程内**的：`runner._active[run_id]` 存活跃的 Harness，
`cancel()` 直接调 `harness.cancel()`。

多进程部署下，`POST /ai/manus/cancel/{run_id}` 请求很可能落到**另一个 worker** ——
那里没有这个 run_id 的活跃句柄，`_active.get(run_id)` 返回 `None`，
接口直接 404 "任务不存在或已结束"。

结果：**取消功能在多进程下等于没有**。

做法
----
用 DB 存取消标记（跨进程可见），执行侧**轮询**这个标记。

两个动作：
1. `request_cancel(run_id)` —— 写 DB 标记（**谁**取消的也记上）；
2. `is_cancelled(run_id)` —— 执行侧轮询，发现标记就退出。

存储
----
默认用 MySQL（`agent_task.status = 'CANCEL_REQUESTED'`），
数据库不可用时降级到进程内字典 —— 单进程开发环境仍能工作。

为什么不用 Redis
--------------
`requirements.txt` 没有 Redis 依赖，且 MySQL 已经在了 ——
为一个取消标记引入新中间件不划算。
真要多副本高频取消，Redis 是更合适的选择（那是阶段 10 之后的优化）。
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

# 取消标记的中间状态 —— 与最终态 CANCELLED 区分
#
# 为什么要有中间态
# --------------
# `CANCELLED` 表示"已经停了"，`CANCEL_REQUESTED` 表示"有人要求停，
# 但任务可能还在跑"。执行侧读到 CANCEL_REQUESTED 才会退出。
#
# 如果只用 CANCELLED：写标记和任务真正结束是同一个状态，
# 执行侧读到它时任务可能还在跑 —— 语义就乱了。
STATUS_CANCEL_REQUESTED = "CANCEL_REQUESTED"
STATUS_CANCELLED = "CANCELLED"


@dataclass
class CancelRecord:
    """一条取消记录。"""

    run_id: str
    requested_by: str | None = None
    requested_at: float = 0.0
    source: str = "api"      # api / harness / system

    def to_dict(self) -> dict[str, Any]:
        return {
            "runId": self.run_id,
            "requestedBy": self.requested_by,
            "requestedAt": self.requested_at,
            "source": self.source,
        }


class CancelHandle:
    """取消句柄：内存 + MySQL 双写。

    内存是第一道（快），DB 是跨进程的那道（权威）。
    查的时候**两个都查** —— 任何一个说"要取消"就算要取消。
    """

    def __init__(self) -> None:
        self._local: dict[str, CancelRecord] = {}

    # -- 写 -----------------------------------------------------------------
    def request_cancel(
        self,
        run_id: str,
        *,
        user_id: str | None = None,
        source: str = "api",
    ) -> CancelRecord:
        """登记取消请求。"""
        record = CancelRecord(
            run_id=run_id,
            requested_by=user_id,
            requested_at=time.time(),
            source=source,
        )
        self._local[run_id] = record
        self._write_db(record)
        return record

    def _write_db(self, record: CancelRecord) -> None:
        """把取消标记写进 DB（失败只记日志）。"""
        try:
            from sqlalchemy import select, update

            from app.agent.task_store import AgentTask, AgentTaskStore
            from app.db.session import SessionLocal

            with SessionLocal() as db:
                row = db.scalar(
                    select(AgentTask).where(AgentTask.task_id == record.run_id)
                )
                if row is None:
                    return
                if row.status in (STATUS_CANCELLED, "SUCCESS", "FAILED"):
                    # 已经结束了 —— 不用改
                    return
                row.status = STATUS_CANCEL_REQUESTED
                row.error_message = (
                    f"任务被取消（请求人：{record.requested_by or 'unknown'}）"
                )
                db.commit()
        except Exception:
            # DB 不可用时降级为纯内存 —— 单进程仍能工作
            logger.warning(
                "cancel handle db write failed (fallback to memory) run_id=%s",
                record.run_id,
                exc_info=True,
            )

    # -- 读 -----------------------------------------------------------------
    def was_requested(self, run_id: str) -> bool:
        """这个 run_id 是否被请求过取消。"""
        if run_id in self._local:
            return True
        return self._read_db(run_id)

    def is_cancelled(self, run_id: str) -> bool:
        """执行侧轮询用 —— 与 `was_requested` 同义。

        单独一个名字是为了让**调用点的意图**清楚：
        - 控制端问 "was_requested"（我要取消）；
        - 执行端问 "is_cancelled"（我要退出了）。
        """
        return self.was_requested(run_id)

    def _read_db(self, run_id: str) -> bool:
        try:
            from sqlalchemy import select

            from app.agent.task_store import AgentTask
            from app.db.session import SessionLocal

            with SessionLocal() as db:
                row = db.scalar(
                    select(AgentTask).where(AgentTask.task_id == run_id)
                )
                if row is None:
                    return False
                return row.status in (
                    STATUS_CANCEL_REQUESTED,
                    STATUS_CANCELLED,
                )
        except Exception:
            return False

    def get(self, run_id: str) -> CancelRecord | None:
        """取取消记录。"""
        return self._local.get(run_id)

    def clear(self, run_id: str) -> None:
        """清理取消标记（任务结束后）。"""
        self._local.pop(run_id, None)

    def list_pending(self) -> list[CancelRecord]:
        return list(self._local.values())


# 全局单例
cancel_handle = CancelHandle()
