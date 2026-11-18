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

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from threading import RLock
from typing import Any

from app.schema import AgentState, Message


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


run_state_store = InMemoryAgentRunStateStore()
