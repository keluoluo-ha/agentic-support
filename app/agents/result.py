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


class PlanStatus(StrEnum):
    """整个计划的运行时状态（阶段 9.3）。

    为什么需要**计划级**状态
    ----------------------
    阶段 9.3 要求"并行子任务中有需要确认的，**暂停整个计划**等待确认"。

    只看步骤状态是不够的：并行层里可能一个子任务 WAITING、另一个 SUCCESS，
    此时"计划是什么状态"没有答案 —— 步骤列表里两种状态都有。

    `WAITING` 必须在**计划级**也标出来，否则：
    - 用户不知道整个请求还悬着（只有一个子任务在等确认）；
    - 续跑时不知道该不该从哪恢复。
    """

    PLANNED = "PLANNED"
    RUNNING = "RUNNING"
    WAITING = "WAITING"      # 有步骤在等用户确认 / 等人工
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"      # 部分步骤失败
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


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
        """所有步骤都到达终态。

        注意：**WAITING 不是终态** —— 计划还在等用户确认，
        还没结束。这正是阶段 9.2「续跑时从该状态恢复」的前提。
        """
        return all(s.status.is_terminal for s in self.steps) if self.steps else True

    def any_failed(self) -> bool:
        return any(s.status == PlanStepStatus.FAILED for s in self.steps)

    # -- 阶段 9.1：依赖失败 -> 下游跳过 ------------------------------------
    def skip_blocked_steps(self) -> list[PlanStep]:
        """把**依赖已失败步骤**的待执行步骤标记为 `SKIPPED`。

        阶段 9.1：「上一步失败时，依赖它的步骤标记为跳过」。

        为什么必须显式跳过
        ------------------
        不跳过的话，下游步骤会**照常执行** —— 它拿到的输入来自
        一个失败的前置步骤（比如"查到了订单号"这一步失败了，
        下一步"查这个订单的物流"就会去查一个不存在的订单号）。

        这不是"少做一件事"，而是"基于错误前提做了一件事" ——
        结果必然是错的，而且错的答案会被整合进最终回复。

        判定：直接依赖**任何**一个 FAILED/CANCELLED 的步骤即跳过。
        （传递性会自然生效 —— 下游被标 SKIPPED 后，它的下游也会被跳过。）

        返回被跳过的步骤列表（调用方用来记 Trace）。
        """
        skipped: list[PlanStep] = []
        # 多轮：跳过的步骤会让它的下游也变成"依赖已失败"
        while True:
            blocking = {
                s.step_id
                for s in self.steps
                if s.status in (
                    PlanStepStatus.FAILED,
                    PlanStepStatus.CANCELLED,
                    # 阶段 9.1：传递性 —— 已经被跳过的步骤，
                    # 它的下游同样不该执行（它拿到的前提本身就不成立）。
                    PlanStepStatus.SKIPPED,
                )
            }
            if not blocking:
                break
            newly = [
                s for s in self.steps
                if s.status == PlanStepStatus.PENDING
                and any(dep in blocking for dep in s.depends_on)
            ]
            if not newly:
                break
            for step in newly:
                step.status = PlanStepStatus.SKIPPED
                step.error = "依赖的前置步骤失败，已跳过"
                step.ended_at = time.time()
                skipped.append(step)
        return skipped

    # -- 阶段 9.2：执行中调整目标 Agent -------------------------------------
    def reassign_step(
        self,
        step_id: str,
        agent_name: str,
        *,
        reason: str = "",
    ) -> PlanStep | None:
        """把某一步的**目标 Agent** 改成另一个。

        阶段 9.2：「支持执行中调整后续步骤的目标 Agent」。

        只允许改**尚未开始**的步骤 —— 已经跑完的步骤改 Agent 没有意义
        （结果已经产生了）。

        `revision` 字段记录这一步被改过几次 —— 配合计划的 `version`
        就能还原出"这个计划被调整过几次、每次改了什么"。

        **改派会解除依赖**
        ------------------
        改派的语义是"这个活换一家干" —— 换的那家**不依赖**失败的前置步骤
        （它能独立完成这个任务）。

        如果保留依赖，改派后的步骤会立刻被 `skip_blocked_steps()` 跳过 ——
        改派就白做了。这是实现时踩到的坑：改派与跳过必须有明确的先后语义。

        返回改后的步骤（步骤不存在或已开始则返回 None）。
        """
        step = self.step(step_id)
        if step is None:
            return None
        if step.status not in (PlanStepStatus.PENDING,):
            return None
        step.agent_name = agent_name
        step.revision += 1
        step.task = step.task or f"转交给 {agent_name} 处理"
        # 解除依赖 —— 改派后这一步独立执行
        step.depends_on = []
        self.updated_at = time.time()
        return step

    # -- 阶段 9.3：计划级状态 ------------------------------------------------
    def refresh_status(self) -> PlanStatus:
        """根据步骤状态刷新**计划级**状态。

        优先级（从"最需要人介入"到"最正常"）：
        1. 有步骤 WAITING -> `WAITING`（等确认/等人工，**暂停整个计划**）
        2. 有步骤 FAILED  -> `PARTIAL`（部分失败）
        3. 全部 DONE       -> `COMPLETED`
        4. 还有待执行      -> `RUNNING`
        """
        if not self.steps:
            self.status = str(PlanStatus.PLANNED)
            return PlanStatus.PLANNED

        statuses = [s.status for s in self.steps]
        if any(s == PlanStepStatus.WAITING for s in statuses):
            new_status = PlanStatus.WAITING
        elif any(s in (PlanStepStatus.FAILED, PlanStepStatus.CANCELLED) for s in statuses):
            new_status = PlanStatus.PARTIAL
        elif all(s == PlanStepStatus.DONE for s in statuses):
            new_status = PlanStatus.COMPLETED
        elif any(s in (PlanStepStatus.RUNNING,) for s in statuses):
            new_status = PlanStatus.RUNNING
        else:
            new_status = PlanStatus.PLANNED

        self.status = str(new_status)
        return new_status

    @property
    def is_waiting(self) -> bool:
        """计划是否处于**等待**状态（需要用户确认或人工介入）。"""
        return self.status == str(PlanStatus.WAITING)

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
