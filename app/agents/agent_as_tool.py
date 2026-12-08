"""`AgentAsTool`：把一个业务 Agent 包装成工具（阶段 5.3）。

核心思想
--------
业务 Agent 不直接互相调用，而是被包装成**工具**，交给父 Agent（Supervisor）
用 function calling 调起来。这样做的好处：

1. **父 Agent 只需学一个调用约定**（`delegate_to_<agent>(task=...)`），
   而不是为每个业务 Agent 学一套交互协议；
2. **子 Agent 的执行天然受父级控制** —— 父级设了工具超时/次数上限，
   子调用也受约束；
3. **子 Agent 的轨迹独立成条**，通过 `root_task_id` / `parent_task_id`
   挂回父级，可以按根任务聚合。

执行流程
--------
    父 Agent 调用 delegate_to_order(task="查一下我的订单状态")
      |
      +-- 1. 建子 Agent 实例（按 AgentSpec 装配）
      +-- 2. 建**子 Harness**（超时 = min(子配置超时, 父级剩余时间)）
      +-- 3. 在 ContextVar 里写入子 task_id（root_task_id / user_id 继承）
      +-- 4. 跑子 Agent
      +-- 5. 把 AgentResult 摘要写回**父 Trace**
      +-- 6. 返回 AgentResult 的文本形式给父模型

超时约束（任务书明确要求）
--------------------------
"子 Harness 的超时不得超过父级的剩余时间。"

实现：`child_timeout = min(child_spec_timeout, parent_remaining)`。
父级剩余时间从父 Agent 的 `total_timeout` 与已耗时推算；
如果父级没有设总超时，就用子自己的超时。

为什么这么约束
--------------
如果子 Agent 的超时比父级剩余时间长，那么父级已经超时的任务
还会继续等子 Agent 跑完 —— 总耗时失控，父级的超时形同虚设。

Pydantic 约束
-------------
`BaseTool` 继承自 LangChain 的 `BaseTool`（Pydantic 模型），
**不能随意设置未声明的属性**（`extra='ignore'` 会静默丢弃）。
所以 `spec` / `parent_agent` 等都声明为**模型字段**。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from pydantic import BaseModel

from app.agent.context import current_root_task_id, current_user_id
from app.agent.harness import AgentHarness, HarnessLimits
from app.agent.state import ExecutionStatus
from app.agent.trace import StepKind, StepStatus, summarize_text
from app.agents.result import AgentResult, AgentStatus
from app.agents.spec import AgentSpec
from app.tools.base_tool import BaseTool

logger = logging.getLogger(__name__)


class DelegateInput(BaseModel):
    """委托给业务 Agent 的入参。"""

    task: str = ""


class AgentAsTool(BaseTool):
    """把一个业务 Agent 包装成 LangChain 工具。

    参数
        spec:          业务 Agent 规格（必填）
        parent_agent:  父 Agent（用于算剩余时间、写父 Trace）
        role:          会话角色
        llm:           模型客户端（None = 用默认）
        tool_timeout:  子 Harness 的超时上限（秒）
        max_steps:     子 Agent 的最大步数
    """

    model_config = {"arbitrary_types_allowed": True, "extra": "ignore"}

    name: str = ""
    description: str = ""
    args_schema: type[BaseModel] = DelegateInput

    # --- 非 LangChain 字段（Pydantic 声明，不设就是被忽略） ---
    spec: AgentSpec
    parent_agent: Any = None
    role: str = "customer"
    llm: Any = None
    tool_timeout: float | None = 60.0
    max_steps: int | None = None

    def __init__(
        self,
        spec: AgentSpec,
        *,
        parent_agent: Any | None = None,
        role: str = "customer",
        llm: Any | None = None,
        tool_timeout: float | None = 60.0,
        max_steps: int | None = None,
        **kwargs: Any,
    ):
        super().__init__(
            name=f"delegate_to_{_snake(spec.name)}",
            description=(
                f"把任务委托给专用的 {spec.name} 处理。{spec.description}"
                f"当问题属于该 Agent 负责的业务域时使用它；"
                f"它拥有更专业的信息与工具。调用后返回它的结论。"
            ),
            args_schema=DelegateInput,
            spec=spec,
            parent_agent=parent_agent,
            role=role,
            llm=llm,
            tool_timeout=tool_timeout,
            max_steps=max_steps,
            **kwargs,
        )

    # -- 同步入口（LangChain 要求 _run 存在） --------------------------------
    def _run(self, **kwargs) -> str:
        """同步入口 —— 本工具是异步的，同步调用下直接报错。

        Agent 走的是 `ainvoke` -> `_arun`，这里只是为了满足
        LangChain BaseTool 的抽象接口。
        """
        raise NotImplementedError(
            "AgentAsTool 只能异步调用（_arun）；请使用 await tool.ainvoke(...)"
        )

    # -- 异步执行 -----------------------------------------------------------
    async def _arun(self, task: str = "", **kwargs) -> str:
        """执行子 Agent，返回 `AgentResult` 的文本形式。"""
        result = await self.run_agent(task)
        return result.to_text()

    async def run_agent(self, task: str) -> AgentResult:
        """核心逻辑：建子 Agent -> 跑子 Harness -> 汇总成 `AgentResult`。

        这个方法把执行细节收在一处，便于测试直接调用（不经过 LangChain）。
        """
        from app.agent.context import execution_context
        from app.agents.builder import build_business_agent

        started = time.perf_counter()
        root_task_id = current_root_task_id()
        parent_task_id = self.parent_agent.execution.task_id if self.parent_agent else None

        # 1. 记录派发（父 Trace）
        self._record_dispatch(task)

        # 2. 造子 Agent
        try:
            child = build_business_agent(
                self.spec, role=self.role, llm=self.llm
            )
        except Exception as exc:
            logger.exception("build child agent failed agent=%s", self.spec.name)
            result = AgentResult(
                agent_name=self.spec.name,
                root_task_id=root_task_id,
                status=AgentStatus.FAILED,
                error_code="AGENT_BUILD_FAILED",
                error_message=str(exc),
            )
            self._record_result(result)
            return result

        # 3. 子 Harness：超时不得超过父级剩余时间
        limits = self._child_limits()
        harness = AgentHarness(child, limits)

        # 4. 绑定层级：root_task_id 继承，parent_task_id 指向父级
        child.bind_context(
            conversation_id=self.parent_agent.execution.conversation_id
            if self.parent_agent else None,
            user_id=current_user_id(),
        )
        child.execution.root_task_id = root_task_id or child.execution.task_id
        child.execution.parent_task_id = parent_task_id
        child.trace.root_task_id = child.execution.root_task_id
        child.trace.parent_task_id = parent_task_id
        child.trace.conversation_id = child.execution.conversation_id
        child.trace.user_id = child.execution.user_id

        # 5. 执行（在自己的 ContextVar 作用域里，子 task_id 不影响父级）
        child_task_id = child.execution.task_id
        try:
            with execution_context(
                task_id=child_task_id,
                root_task_id=child.execution.root_task_id,
                user_id=child.execution.user_id,
                conversation_id=child.execution.conversation_id,
                agent_name=self.spec.name,
            ):
                harness_result = await harness.run(task)
            result = self._to_agent_result(harness_result, child, child_task_id)
            # 阶段 7：把子 Agent 抛出的 confirm 事件**转发给父级**。
            # 不转发的话，Multi 模式下用户永远收不到"请确认这次写操作"的提示 ——
            # 子 Agent 自己截获了事件，但 SSE 是父级在输出。
            self._relay_child_events(child)
        except asyncio.CancelledError:
            # 父级被取消 —— 子级必须一起停，否则父级返回后子级还在跑
            child.cancel()
            raise
        except Exception as exc:
            logger.exception("child agent run failed agent=%s", self.spec.name)
            result = AgentResult(
                agent_name=self.spec.name,
                task_id=child_task_id,
                root_task_id=child.execution.root_task_id,
                status=AgentStatus.FAILED,
                error_code="AGENT_INTERNAL",
                error_message=str(exc),
            )

        result.elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
        # 6. 子结果摘要写回父 Trace
        self._record_result(result)
        return result

    # -- 子 Harness 限制 ----------------------------------------------------
    def _relay_child_events(self, child: Any) -> None:
        """把子 Agent 抛出的事件转发到当前作用域的事件通道（阶段 7）。

        子 Agent 的 `pending_events` 里有 confirm 事件时，
        父级（Supervisor / 上层 Agent）需要把它再抛一次 ——
        否则事件停在子 Agent 里，永远到不了 SSE。
        """
        from app.agent.context import emit_context_event

        pending = getattr(child, "pending_events", None) or []
        for event in pending:
            event_type = event.get("type")
            payload = event.get("data")
            if not event_type or not isinstance(payload, dict):
                continue
            payload = {**payload, "agent": self.spec.name}
            emit_context_event(event_type, payload)
        if pending:
            child.pending_events = []

    def _child_limits(self) -> HarnessLimits:
        """构造子 Harness 的执行上限。

        **超时不得超过父级剩余时间** —— 这是任务书的硬要求。
        """
        child_timeout = self.tool_timeout
        spec_timeout = self.spec.limits.get("total_timeout")
        if isinstance(spec_timeout, (int, float)):
            child_timeout = (
                min(child_timeout, float(spec_timeout))
                if child_timeout
                else float(spec_timeout)
            )

        remaining = self._parent_remaining()
        if remaining is not None:
            child_timeout = (
                remaining if child_timeout is None else min(child_timeout, remaining)
            )

        # 给一点点余量，避免子级刚好卡在边界上被误判超时
        if child_timeout is not None:
            child_timeout = max(child_timeout - 0.5, 0.1)

        max_steps = self.max_steps
        if max_steps is None:
            spec_steps = self.spec.limits.get("max_steps")
            if isinstance(spec_steps, int):
                max_steps = spec_steps
        if max_steps is None:
            max_steps = 10

        return HarnessLimits(
            max_steps=max_steps,
            max_tool_calls=self.spec.limits.get("max_tool_calls"),
            tool_timeout=self.spec.limits.get("tool_timeout"),
            total_timeout=child_timeout,
        )

    def _parent_remaining(self) -> float | None:
        """父级的剩余时间（秒）。

        父级没设 `total_timeout` -> 返回 None（不约束子级）。
        """
        if self.parent_agent is None:
            return None
        total_timeout = getattr(self.parent_agent, "total_timeout", None)
        if not total_timeout:
            return None
        started = self.parent_agent.execution.started_at
        elapsed = time.time() - started
        remaining = float(total_timeout) - elapsed
        # 已经超时了就不给子级任何时间
        return max(remaining, 0.1)

    # -- 结果转换 -----------------------------------------------------------
    def _to_agent_result(
        self, harness_result: Any, child: Any, child_task_id: str
    ) -> AgentResult:
        """把 Harness 结果转成 `AgentResult`。"""
        execution = child.execution
        status = harness_result.status

        if status == ExecutionStatus.SUCCESS:
            agent_status = AgentStatus.SUCCESS
        elif status == ExecutionStatus.TIMEOUT:
            agent_status = AgentStatus.TIMEOUT
        elif status == ExecutionStatus.CANCELLED:
            agent_status = AgentStatus.CANCELLED
        elif status == ExecutionStatus.WAITING_FOR_HUMAN:
            agent_status = AgentStatus.WAITING
        else:
            agent_status = AgentStatus.FAILED

        # 工具调用有失败但整体成功 -> PARTIAL（父级需要知道"部分信息不可靠"）
        if agent_status == AgentStatus.SUCCESS and execution.tool_error_count > 0:
            agent_status = AgentStatus.PARTIAL

        answer = harness_result.final_result or execution.final_result or ""
        return AgentResult(
            agent_name=self.spec.name,
            task_id=child_task_id,
            root_task_id=child.execution.root_task_id,
            status=agent_status,
            answer=answer,
            summary=summarize_text(answer, 300),
            error_code=harness_result.error_code,
            error_message=harness_result.error_message,
            tool_calls=[c.tool_name for c in execution.tool_calls],
            steps=execution.current_step,
        )

    # -- Trace --------------------------------------------------------------
    def _record_dispatch(self, task: str) -> None:
        """在**父 Trace** 记录派发。"""
        if self.parent_agent is None:
            return
        self.parent_agent.trace.record(
            StepKind.AGENT_DISPATCH,
            status=StepStatus.OK,
            tool_name=self.name,
            tool_args_summary=summarize_text(task, 200),
            extra={
                "target_agent": self.spec.name,
                "agent_description": self.spec.description,
                "risk": self.spec.risk,
                "data_scope": self.spec.data_scope,
            },
        )

    def _record_result(self, result: AgentResult) -> None:
        """在**父 Trace** 写回子结果摘要。"""
        if self.parent_agent is None:
            return
        self.parent_agent.trace.record(
            StepKind.AGENT_RESULT,
            status=StepStatus.OK if result.success else StepStatus.FAILED,
            tool_name=self.name,
            tool_result_summary=summarize_text(result.summary or result.answer, 300),
            error_code=result.error_code,
            error_message=result.error_message,
            extra={
                "target_agent": result.agent_name,
                "child_task_id": result.task_id,
                "root_task_id": result.root_task_id,
                "child_status": str(result.status),
                "child_tool_calls": result.tool_calls,
                "child_steps": result.steps,
                "child_elapsed_ms": result.elapsed_ms,
            },
        )


def _snake(name: str) -> str:
    """`OrderFulfilmentAgent` -> `order_fulfilment_agent`。

    缩写边界也要处理：`CRMAgent` -> `crm_agent`（不是 `crmagent`）。
    规则：在当前大写字母前插入下划线，当且仅当
    - 前一个字符是**小写字母或数字**（`rF` -> `r_F`），或
    - 前一个字符是大写、且**下一个字符是小写**（`CRMA` -> `CRM_A`）。
    """
    out: list[str] = []
    for i, ch in enumerate(name):
        if ch.isupper() and i > 0:
            prev = name[i - 1]
            next_ch = name[i + 1] if i + 1 < len(name) else ""
            is_boundary = not prev.isupper() or (next_ch and next_ch.islower())
            if is_boundary:
                out.append("_")
        out.append(ch.lower())
    return "".join(out)


def build_agent_tools(
    specs: list[AgentSpec],
    *,
    parent_agent: Any | None = None,
    role: str = "customer",
    llm: Any | None = None,
    tool_timeout: float | None = 60.0,
) -> list[AgentAsTool]:
    """把一组 `AgentSpec` 批量包装成工具。"""
    return [
        AgentAsTool(
            spec,
            parent_agent=parent_agent,
            role=role,
            llm=llm,
            tool_timeout=tool_timeout,
        )
        for spec in specs
    ]
