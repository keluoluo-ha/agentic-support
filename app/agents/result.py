"""Multi-Agent 协作的数据结构（阶段 5.2）。

三个概念，职责完全不同：

| 结构 | 回答的问题 | 生命周期 |
|---|---|---|
| `AgentResult` | **一个**子 Agent 执行完得到了什么 | 一次子调用 |
| `PlanStep` | 计划里的**一步**（谁做、做什么、依赖谁） | 一个计划版本 |
| `PlanState` | 整个计划现在到哪了 | 一个根任务的执行期 |

为什么要分开
------------
它们处在**三个不同的层级**，混在一起就会出现"计划状态"和"单步结果"
互相污染 —— 比如子 Agent 返回结果时顺手改了计划状态，
Supervisor 就无法判断"这一步失败了"还是"整个计划失败了"。

分开之后：
- `AgentResult` 是**子 Agent 的返回值**，接口契约清晰，可以被当工具结果传回父级；
- `PlanStep` 是**声明**，不含运行时状态（状态在 `PlanState` 里）；
- `PlanState` 持有**运行时**的每步状态，支持"等待用户""跳过"等中间态。

状态取值
--------
`PlanStepStatus` 的语义要严格区分：

| 状态 | 含义 | 能否继续 |
|---|---|---|
| `PENDING` | 还没开始 | 是 |
| `RUNNING` | 正在执行 | 是 |
| `DONE` | 成功完成 | 是 |
| `FAILED` | 执行失败 | 依赖它的步骤标记 `SKIPPED` |
| `SKIPPED` | 因依赖失败而跳过 | 否 |
| `WAITING` | 等待用户确认 / 等待人工 | 否（续跑时从此处恢复） |
| `CANCELLED` | 被取消 | 否 |

`WAITING` 单独存在很重要 —— 阶段 7 的写操作确认会让计划停在半路，
如果只有 `RUNNING` 一个中间态，就无法表达"停在这里等用户点确认"。
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


# ---------------------------------------------------------------------------
# AgentResult
# ---------------------------------------------------------------------------


class AgentStatus(StrEnum):
    """一个子 Agent 的执行结果状态。"""

    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    PARTIAL = "PARTIAL"      # 部分成功（如多工具调用里有的失败）
    WAITING = "WAITING"       # 等待用户 / 人工
    CANCELLED = "CANCELLED"
    TIMEOUT = "TIMEOUT"

    @property
    def is_terminal(self) -> bool:
        return self in (
            AgentStatus.SUCCESS, AgentStatus.FAILED,
            AgentStatus.CANCELLED, AgentStatus.TIMEOUT,
        )


@dataclass
class AgentResult:
    """一个子 Agent 的执行结果（`AgentAsTool` 的返回值）。

    字段
        agent_name:     哪个 Agent 执行的
        task_id:        子任务的 task_id
        root_task_id:   根任务 ID（跨层聚合用）
        status:         执行状态
        answer:         最终回答文本（给父 Agent 看的摘要）
        summary:        精简摘要（写进父 Trace 用，比 answer 更短）
        error_code:     错误码
        error_message:  错误信息
        tool_calls:     子 Agent 调了哪些工具
        steps:          执行的步数
        elapsed_ms:     耗时
        artifacts:      附加产物（如建好的工单号）
    """

    agent_name: str = ""
    task_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    root_task_id: str | None = None
    status: AgentStatus = AgentStatus.SUCCESS
    answer: str = ""
    summary: str = ""
    error_code: str | None = None
    error_message: str | None = None
    tool_calls: list[str] = field(default_factory=list)
    steps: int = 0
    elapsed_ms: float = 0.0
    artifacts: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)

    @property
    def success(self) -> bool:
        return self.status in (AgentStatus.SUCCESS, AgentStatus.PARTIAL)

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_name": self.agent_name,
            "task_id": self.task_id,
            "root_task_id": self.root_task_id,
            "status": str(self.status),
            "answer": self.answer,
            "summary": self.summary,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "tool_calls": list(self.tool_calls),
            "steps": self.steps,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "artifacts": dict(self.artifacts),
            "created_at": self.created_at,
        }

    def to_text(self, limit: int = 500) -> str:
        """给父 Agent 看的文本形式（当工具结果用）。

        只带**结论 + 状态**，不带思维链。父 Agent 拿到的是"子 Agent 说了什么"，
        而不是"子 Agent 怎么想的"。
        """
        parts = [f"[{self.agent_name or 'agent'}] 状态: {self.status}"]
        if self.summary:
            parts.append(f"摘要: {self.summary}")
        elif self.answer:
            parts.append(f"回答: {self.answer[:limit]}")
        if self.tool_calls:
            parts.append(f"调用工具: {', '.join(self.tool_calls)}")
        if self.error_message:
            parts.append(f"错误: {self.error_message[:200]}")
        return "\n".join(parts)


# ---------------------------------------------------------------------------
# PlanStep
# ---------------------------------------------------------------------------


class PlanStepStatus(StrEnum):
    """计划一步的运行时状态。"""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    DONE = "DONE"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    WAITING = "WAITING"
    CANCELLED = "CANCELLED"

    @property
    def is_terminal(self) -> bool:
        return self in (
            PlanStepStatus.DONE, PlanStepStatus.FAILED,
            PlanStepStatus.SKIPPED, PlanStepStatus.CANCELLED,
        )

    @property
    def is_blocking(self) -> bool:
        """是否阻塞后续步骤。"""
        return self in (PlanStepStatus.FAILED, PlanStepStatus.WAITING)


@dataclass
class PlanStep:
    """计划里的一步（**声明**，不含运行时结果）。

    字段
        step_id:     步骤 ID
        agent_name:  派给哪个 Agent
        task:        任务说明（给子 Agent 的输入）
        depends_on:  依赖的步骤 ID 列表（空 = 无依赖）
        status:      运行时状态
        result:      执行结果（`AgentResult`）
        error:       失败原因
        started_at / ended_at: 时间戳
        revision:    计划修订时递增（阶段 9：执行中调整后续步骤的目标 Agent）
    """

    step_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    agent_name: str = ""
    task: str = ""
    depends_on: list[str] = field(default_factory=list)
    status: PlanStepStatus = PlanStepStatus.PENDING
    result: AgentResult | None = None
    error: str | None = None
    started_at: float | None = None
    ended_at: float | None = None
    revision: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "agent_name": self.agent_name,
            "task": self.task,
            "depends_on": list(self.depends_on),
            "status": str(self.status),
            "result": self.result.to_dict() if self.result else None,
            "error": self.error,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "revision": self.revision,
        }


# ---------------------------------------------------------------------------
# PlanState
# ---------------------------------------------------------------------------


@dataclass
class PlanState:
    """整个计划的运行时状态。

    字段
        root_task_id:  根任务 ID
        version:       计划版本号（每次修订 +1，阶段 9 用）
        steps:         步骤列表
        status:        整体状态
        created_at / updated_at: 时间戳
    """

    root_task_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    version: int = 1
    steps: list[PlanStep] = field(default_factory=list)
    status: str = "PLANNED"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    # -- 步骤访问 -----------------------------------------------------------
    def step(self, step_id: str) -> PlanStep | None:
        for s in self.steps:
            if s.step_id == step_id:
                return s
        return None

    def add_step(self, step: PlanStep) -> PlanStep:
        self.steps.append(step)
        self.updated_at = time.time()
        return step

    def steps_by_agent(self, agent_name: str) -> list[PlanStep]:
        return [s for s in self.steps if s.agent_name == agent_name]

    # -- 调度辅助 -----------------------------------------------------------
    def ready_steps(self) -> list[PlanStep]:
        """当前**可以执行**的步骤。

        判定：状态 PENDING，且所有依赖都已 DONE。
        """
        done = {s.step_id for s in self.steps if s.status == PlanStepStatus.DONE}
        return [
            s for s in self.steps
            if s.status == PlanStepStatus.PENDING
            and all(dep in done for dep in s.depends_on)
        ]

    def has_blocked_steps(self) -> bool:
        """是否有步骤因依赖失败而被阻塞。"""
        failed = {s.step_id for s in self.steps if s.status == PlanStepStatus.FAILED}
        if not failed:
            return False
        return any(
            s.status == PlanStepStatus.PENDING
            and any(dep in failed for dep in s.depends_on)
            for s in self.steps
        )

    def waiting_steps(self) -> list[PlanStep]:
        """等待用户 / 人工的步骤（续跑时从这里恢复）。"""
        return [s for s in self.steps if s.status == PlanStepStatus.WAITING]

    def is_complete(self) -> bool:
        """所有步骤都到达终态。"""
        return all(s.status.is_terminal for s in self.steps) if self.steps else True

    def any_failed(self) -> bool:
        return any(s.status == PlanStepStatus.FAILED for s in self.steps)

    # -- 变更 ---------------------------------------------------------------
    def revise(self) -> int:
        """计划修订：版本号 +1。"""
        self.version += 1
        self.updated_at = time.time()
        return self.version

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_task_id": self.root_task_id,
            "version": self.version,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "steps": [s.to_dict() for s in self.steps],
        }
