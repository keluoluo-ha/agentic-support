"""统一 Agent 执行状态（第二阶段核心）。

第一阶段审查报告发现：原 `app/agent/base.py` 只有 `state: AgentState` 一个枚举字段，
task_id / conversation_id / user_id / 步骤 / 工具记录 / token / 耗时 / 错误信息
全部散落在各个类的属性里，无法统一导出，也无法被评测系统消费。

本模块提供 `AgentExecutionState`：一个 Pydantic 模型，承载一次执行的完整状态。
不引入状态机框架（任务书明确要求），只做数据建模 + 少量不变量检查。
"""
from __future__ import annotations

import time
import uuid
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class ExecutionStatus(StrEnum):
    """一次任务执行的生命周期状态。"""

    CREATED = "CREATED"
    RUNNING = "RUNNING"
    WAITING_FOR_HUMAN = "WAITING_FOR_HUMAN"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    TIMEOUT = "TIMEOUT"

    @property
    def is_terminal(self) -> bool:
        return self in (ExecutionStatus.SUCCESS, ExecutionStatus.FAILED,
                        ExecutionStatus.CANCELLED, ExecutionStatus.TIMEOUT)


class ToolCallRecord(BaseModel):
    """单次工具调用的记录（结构化，不含思维链）。"""

    tool_call_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    tool_name: str
    args_summary: str = ""
    result_summary: str = ""
    status: str = "OK"
    error_code: str | None = None
    error_category: str | None = None
    error_message: str | None = None
    elapsed_ms: float = 0.0
    attempt: int = 1
    started_at: float = Field(default_factory=time.time)


class SkillRef(BaseModel):
    """已加载 Skill 的引用。"""

    name: str
    version: str = "unknown"
    reason: str = ""


class AgentExecutionState(BaseModel):
    """统一 Agent 执行状态。

    字段对应任务书 4.1 的要求：
    task_id / conversation_id / user_id / 执行状态 / 当前步骤 / 当前输入 /
    已加载 Skill / Memory Context / 工具调用记录 / 最终结果 / 错误信息 /
    Token 使用量 / 执行耗时。
    """

    model_config = {"arbitrary_types_allowed": True}

    task_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    conversation_id: str | None = None
    user_id: str | None = None
    agent_name: str = "CustomerServiceAgent"

    # --- 阶段 5：Multi-Agent 层级 ---
    # root_task_id：根任务 ID。Single Agent 模式下等于 task_id；
    # Multi 模式下由 Supervisor 派发，所有子层级共享同一个值。
    root_task_id: str | None = None
    # parent_task_id：父级任务 ID（根任务为 None）。
    parent_task_id: str | None = None

    status: ExecutionStatus = ExecutionStatus.CREATED
    current_step: int = 0
    current_input: str = ""

    loaded_skills: list[SkillRef] = Field(default_factory=list)
    memory_context: str = ""          # 本次注入模型的记忆上下文摘要
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)

    # 阶段 3.2：跨域问题信号 —— 识别出跨域时建议切换 Multi 模式
    is_cross_domain: bool = False
    cross_domains: list[str] = Field(default_factory=list)
    suggested_mode: str | None = None

    final_result: str = ""
    error_code: str | None = None
    error_message: str | None = None

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0

    started_at: float = Field(default_factory=time.time)
    ended_at: float | None = None
    elapsed_ms: float = 0.0

    # 取消信号：Harness 写入，Agent 每步检查
    cancel_requested: bool = False

    def model_post_init(self, __context: Any) -> None:
        """Single Agent 模式下 root_task_id 就是 task_id。

        不让调用方每处都记得传 root_task_id —— 忘记传的话，
        按根任务聚合时这条记录会"消失"（root_task_id 为 NULL 查不到）。
        兜底成 task_id 至少保证记录可查。
        """
        if self.root_task_id is None:
            self.root_task_id = self.task_id

    # -- 变更 ---------------------------------------------------------------
    def mark_running(self) -> None:
        self.status = ExecutionStatus.RUNNING
        self.started_at = time.time()

    def mark_finished(self, result: str = "") -> None:
        self.status = ExecutionStatus.SUCCESS
        self.final_result = result
        self._close()

    def mark_failed(self, error_code: str, message: str) -> None:
        self.status = ExecutionStatus.FAILED
        self.error_code = error_code
        self.error_message = message
        self._close()

    def mark_cancelled(self, error_code: str = "AGENT_CANCELLED", message: str = "任务已取消") -> None:
        self.status = ExecutionStatus.CANCELLED
        self.error_code = error_code
        self.error_message = message
        self._close()

    def mark_timeout(self, message: str = "任务总耗时超过上限") -> None:
        self.status = ExecutionStatus.TIMEOUT
        self.error_code = "AGENT_TIMEOUT"
        self.error_message = message
        self._close()

    def mark_waiting_for_human(self) -> None:
        self.status = ExecutionStatus.WAITING_FOR_HUMAN

    def _close(self) -> None:
        self.ended_at = time.time()
        self.elapsed_ms = round((self.ended_at - self.started_at) * 1000, 2)

    # -- 累加 ---------------------------------------------------------------
    def add_tokens(self, prompt_tokens: int = 0, completion_tokens: int = 0) -> None:
        self.prompt_tokens += prompt_tokens
        self.completion_tokens += completion_tokens
        self.total_tokens += prompt_tokens + completion_tokens

    def add_tool_call(self, record: ToolCallRecord) -> ToolCallRecord:
        self.tool_calls.append(record)
        return record

    def add_skill(self, name: str, version: str = "unknown", reason: str = "") -> None:
        self.loaded_skills.append(SkillRef(name=name, version=version, reason=reason))

    @property
    def tool_call_count(self) -> int:
        return len(self.tool_calls)

    @property
    def tool_error_count(self) -> int:
        return sum(1 for c in self.tool_calls if c.status != "OK")

    # -- 工具审计（第五阶段 8.4） -------------------------------------------
    def tool_audit(self) -> dict[str, dict[str, Any]]:
        """按工具名统计调用次数/成功率/耗时。

        给 S8 评测、S9 失败归因提供"哪个工具最常出问题"的视角。
        """
        stats: dict[str, dict[str, Any]] = {}
        for call in self.tool_calls:
            entry = stats.setdefault(call.tool_name, {
                "tool_name": call.tool_name,
                "calls": 0,
                "errors": 0,
                "error_codes": {},
                "total_ms": 0.0,
                "avg_ms": 0.0,
                "max_ms": 0.0,
            })
            entry["calls"] += 1
            entry["total_ms"] += call.elapsed_ms
            entry["max_ms"] = max(entry["max_ms"], call.elapsed_ms)
            if call.status != "OK":
                entry["errors"] += 1
                code = call.error_code or "UNKNOWN"
                entry["error_codes"][code] = entry["error_codes"].get(code, 0) + 1
        for entry in stats.values():
            entry["avg_ms"] = round(entry["total_ms"] / entry["calls"], 2) if entry["calls"] else 0.0
            entry["total_ms"] = round(entry["total_ms"], 2)
            entry["success_rate"] = round(
                (entry["calls"] - entry["errors"]) / entry["calls"], 4
            ) if entry["calls"] else 1.0
        return stats

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "conversation_id": self.conversation_id,
            "user_id": self.user_id,
            "agent_name": self.agent_name,
            "root_task_id": self.root_task_id,
            "parent_task_id": self.parent_task_id,
            "status": str(self.status),
            "current_step": self.current_step,
            "current_input": self.current_input,
            "loaded_skills": [s.model_dump() for s in self.loaded_skills],
            "is_cross_domain": self.is_cross_domain,
            "cross_domains": list(self.cross_domains),
            "suggested_mode": self.suggested_mode,
            "memory_context": self.memory_context,
            "tool_calls": [c.model_dump() for c in self.tool_calls],
            "final_result": self.final_result,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "elapsed_ms": self.elapsed_ms,
        }
