"""Agent 运行态持久化：支持 ask_human 中断续跑 + 执行轨迹留存。

第二阶段改造：
- 原 `AgentRunState` 只存 memory / steps / state / pending_tool_calls，
  不足以支撑"续跑 + 事后复盘"；
- 现在额外持久化统一执行状态（AgentExecutionState）与执行轨迹（AgentTrace）。

存储实现保持轻量：
- `InMemoryAgentRunStateStore`：进程内字典（默认，原有行为）；
- 第三阶段会补 Redis / MySQL 实现（复用现有依赖，不引入新框架）。
"""
from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from threading import RLock
from typing import Any

from app.schema import AgentState, Message

logger = logging.getLogger(__name__)


@dataclass
class AgentRunState:
    """一次可续跑的执行快照。"""

    run_id: str
    memory: list[Message] = field(default_factory=list)
    steps: int = 0
    state: AgentState = AgentState.IDLE
    pending_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    chat_id: str | None = None
    user_id: str | None = None
    task_id: str | None = None
    # 第二阶段新增：执行状态 + 轨迹（JSON 形式，便于跨进程存储）
    execution: dict[str, Any] = field(default_factory=dict)
    trace: dict[str, Any] = field(default_factory=dict)


class AgentRunStateStore(ABC):
    @abstractmethod
    def get(self, run_id: str) -> AgentRunState | None:
        raise NotImplementedError

    @abstractmethod
    def save(self, run_state: AgentRunState) -> None:
        raise NotImplementedError

    @abstractmethod
    def delete(self, run_id: str) -> None:
        raise NotImplementedError


class InMemoryAgentRunStateStore(AgentRunStateStore):
    """进程内实现：默认使用；生产多副本部署时需换成 Redis/MySQL 实现。"""

    def __init__(self):
        self._states: dict[str, AgentRunState] = {}
        self._lock = RLock()

    def get(self, run_id: str) -> AgentRunState | None:
        with self._lock:
            return self._states.get(run_id)

    def save(self, run_state: AgentRunState) -> None:
        with self._lock:
            self._states[run_state.run_id] = run_state

    def delete(self, run_id: str) -> None:
        with self._lock:
            self._states.pop(run_id, None)

    def list_run_ids(self) -> list[str]:
        with self._lock:
            return list(self._states.keys())


class MySqlAgentRunStateStore(AgentRunStateStore):
    """MySQL 实现：支持多进程/多副本部署（阶段 10.3）。

    为什么需要它
    ------------
    进程内版本在多副本下**续跑直接失效**：
    用户提问落在 worker A，Agent 记下"我正在等用户回答"的快照；
    用户点"提交回答"很可能落到 worker B —— B 进程里的字典是空的，
    接口返回 404 "runId不存在或已过期"。

    快照落库后，任何 worker 都能读到。

    一致性
    ------
    - **写**用 UPSERT（`run_id` 唯一键）—— 后写的覆盖先写的；
    - **删**是真删（任务结束即清理）；
    - 读不到就是 `None`，调用方按"没有快照"处理。

    失败策略
    --------
    **写失败必须抛出**，不能静默吞掉 ——
    静默失败意味着"以为存上了其实没存"，续跑时数据丢失，
    而且**没有任何迹象**表明出错了。
    读失败则返回 `None`（当作没有快照），因为读失败时
    "没有快照"和"读不出来"的行为是一样的（都要让用户重新发起）。
    """

    def get(self, run_id: str) -> AgentRunState | None:
        try:
            from sqlalchemy import select

            from app.agent.persistence import AgentRunStateRecord
            from app.db.session import SessionLocal

            with SessionLocal() as db:
                row = db.scalar(
                    select(AgentRunStateRecord).where(
                        AgentRunStateRecord.run_id == run_id
                    )
                )
                if row is None:
                    return None
                return self._to_state(row)
        except Exception:
            logger.warning("run_state db read failed run_id=%s", run_id, exc_info=True)
            return None

    def save(self, run_state: AgentRunState) -> None:
        """保存快照（UPSERT）。

        写失败**抛异常** —— 静默失败会丢掉续跑所需的数据。
        """
        from sqlalchemy import select

        from app.agent.persistence import AgentRunStateRecord, _dumps
        from app.db.session import SessionLocal

        now = time.time()
        with SessionLocal() as db:
            row = db.scalar(
                select(AgentRunStateRecord).where(
                    AgentRunStateRecord.run_id == run_state.run_id
                )
            )
            if row is None:
                row = AgentRunStateRecord(run_id=run_state.run_id)
                row.created_at = now
                db.add(row)

            row.chat_id = run_state.chat_id
            row.user_id = run_state.user_id
            row.task_id = run_state.task_id
            row.state = str(run_state.state)
            row.steps = run_state.steps
            row.memory_json = _dumps(
                [
                    m.model_dump() if hasattr(m, "model_dump") else m
                    for m in run_state.memory
                ]
            )
            row.pending_tool_calls_json = _dumps(run_state.pending_tool_calls)
            row.execution_json = _dumps(run_state.execution)
            row.trace_json = _dumps(run_state.trace)
            row.updated_at = now
            db.commit()

    def delete(self, run_id: str) -> None:
        try:
            from sqlalchemy import delete

            from app.agent.persistence import AgentRunStateRecord
            from app.db.session import SessionLocal

            with SessionLocal() as db:
                db.execute(
                    delete(AgentRunStateRecord).where(
                        AgentRunStateRecord.run_id == run_id
                    )
                )
                db.commit()
        except Exception:
            logger.warning("run_state db delete failed run_id=%s", run_id, exc_info=True)

    def list_run_ids(self) -> list[str]:
        try:
            from sqlalchemy import select

            from app.agent.persistence import AgentRunStateRecord
            from app.db.session import SessionLocal

            with SessionLocal() as db:
                rows = db.scalars(
                    select(AgentRunStateRecord.run_id).order_by(
                        AgentRunStateRecord.updated_at.desc()
                    )
                ).all()
                return [str(r) for r in rows]
        except Exception:
            return []

    # -- 转换 ---------------------------------------------------------------
    def _to_state(self, row: Any) -> AgentRunState:
        """DB 行 -> `AgentRunState`。"""
        from app.agent.persistence import _loads
        from app.schema import Message

        memory_raw = _loads(row.memory_json, []) or []
        memory: list[Message] = []
        for item in memory_raw:
            try:
                memory.append(Message(**item))
            except Exception:
                continue

        state = AgentState.IDLE
        try:
            state = AgentState(str(row.state))
        except ValueError:
            pass

        return AgentRunState(
            run_id=row.run_id,
            memory=memory,
            steps=int(row.steps or 0),
            state=state,
            pending_tool_calls=_loads(row.pending_tool_calls_json, []) or [],
            chat_id=row.chat_id,
            user_id=row.user_id,
            task_id=row.task_id,
            execution=_loads(row.execution_json, {}) or {},
            trace=_loads(row.trace_json, {}) or {},
        )

from app.agent.persistence import get_run_state_store

run_state_store = get_run_state_store()
