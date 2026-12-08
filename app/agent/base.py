"""Agent 基类：执行循环与状态管理。

第二阶段改造要点（对应第一阶段审查报告 P0-1/P0-2/P0-3）：
- 统一执行状态：引入 `AgentExecutionState`（app/agent/state.py），不再用零散属性；
- 引入 Trace：每步记录结构化执行轨迹（app/agent/trace.py）；
- 修复续跑崩溃（C1）：实现 `restore_run_state`；
- 工具失败不再终止整轮对话（C2/C3）：异常分类后回灌 Observation，让模型自行调整；
- 保留原有 `run` / `run_stream` 签名与 SSE 事件协议，前端无需改动。

设计约束：不引入状态机框架；执行上限/超时/取消等控制参数由 Harness（第三阶段）注入。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from abc import ABC, abstractmethod
from typing import Any

from app.agent.context import event_emitter
from app.agent.exceptions import AgentError, ErrorCategory, ErrorCode, classify_exception, friendly_user_message
from app.agent.state import AgentExecutionState, ExecutionStatus, ToolCallRecord
from app.agent.trace import AgentTrace, StepKind, StepStatus, summarize_text
from app.memory.manager import MemoryManager
from app.memory.short_term import BudgetedMemory
from app.schema import AgentState, Function, Memory, Message, ToolCall

logger = logging.getLogger(__name__)


class BaseAgent(ABC):
    name: str = "BaseAgent"
    system_prompt: str = ""
    next_prompt: str = ""
    state: AgentState = AgentState.IDLE
    max_steps: int = 10
    current_steps: int = 0
    memory: Memory

    def __init__(self) -> None:
        # 短期记忆：带 token 预算（第六阶段 5.1）
        # 用 BudgetedMemory 替换原来的朴素 Memory（保留 .messages / .add_message 接口）。
        self.memory = BudgetedMemory()
        # 记忆管理器：统一编排短期/长期/画像（第六阶段）
        self.memory_manager = MemoryManager(short_term=self.memory)
        # 第二阶段新增：统一执行状态 + 执行轨迹
        self.execution: AgentExecutionState = AgentExecutionState(agent_name=self.name)
        self.trace: AgentTrace = AgentTrace(agent_name=self.name)
        # 由 Harness / 控制器注入；默认不限
        self.max_tool_calls: int | None = None
        self.total_timeout: float | None = None
        self._cancelled = False
        # 本轮注入的记忆上下文（画像 + 长期记忆）
        self.memory_context: str = ""
        # 阶段 7：本轮工具抛出的事件（confirm 等）。
        # 工具拿不到外层生成器，只能通过 ContextVar 把事件抛到这里，
        # 由主循环统一 yield 出去（变成 SSE 事件）。
        self.pending_events: list[dict[str, Any]] = []

    # -- 事件收集（阶段 7） --------------------------------------------------
    def _emit_event(self, event_type: str, payload: dict[str, Any]) -> None:
        """事件回调（装进 ContextVar 给工具用）。"""
        self.pending_events.append({"type": event_type, "data": payload})

    def _drain_events(self) -> list[dict[str, Any]]:
        """取走本轮积压的事件。"""
        events = self.pending_events
        self.pending_events = []
        return events

    # -- 上下文 -------------------------------------------------------------
    def bind_context(
        self,
        *,
        conversation_id: str | None = None,
        user_id: str | None = None,
        task_id: str | None = None,
    ) -> None:
        """绑定任务上下文（conversation_id / user_id / task_id）。"""
        if conversation_id is not None:
            self.execution.conversation_id = conversation_id
        if user_id is not None:
            self.execution.user_id = user_id
        if task_id is not None:
            old_task_id = self.execution.task_id
            self.execution.task_id = task_id
            self.trace.task_id = task_id
            # 阶段 5：root_task_id 若还是自动兜底出来的（== 旧 task_id），
            # 必须跟着一起改 —— 否则 task_id 变了、root_task_id 还指着旧值，
            # 这条记录在按根任务聚合时会挂到不存在的根任务下面。
            if self.execution.root_task_id == old_task_id:
                self.execution.root_task_id = task_id
            if self.trace.root_task_id is None or self.trace.root_task_id == old_task_id:
                self.trace.root_task_id = self.execution.root_task_id
            self.trace.conversation_id = conversation_id
            self.trace.user_id = user_id

    def cancel(self) -> None:
        """请求取消当前任务（在每步边界检查）。"""
        self._cancelled = True
        self.execution.cancel_requested = True

    def _check_cancelled(self) -> None:
        if self._cancelled or self.execution.cancel_requested:
            from app.agent.exceptions import AgentCancelledError

            raise AgentCancelledError("用户主动终止任务")

    def _check_deadline(self) -> None:
        """检查总耗时上限。"""
        if self.total_timeout is None:
            return
        elapsed = time.time() - self.execution.started_at
        if elapsed > self.total_timeout:
            from app.agent.exceptions import AgentTimeoutError

            raise AgentTimeoutError(f"任务总耗时超过上限 {self.total_timeout}s")

    # -- 护栏（阶段 4.7） ---------------------------------------------------
    def _apply_input_guardrail(self, user_prompt: str) -> str | None:
        """对用户输入做护栏检查。

        **下沉到 BaseAgent**（而不是只放在 AgentRunner）：护栏是 Agent 的
        安全边界，不能因为调用方"忘了走 Runner"就被绕过 ——
        `agent.run()` 直接调用同样必须受保护。

        命中时：记 Trace + 返回拦截说明（作为系统消息注入），
        让模型自己向用户解释 —— 而不是整个请求 500 崩掉。

        返回拦截说明（未拦截则返回 None）。
        """
        from app.guardrails import block_message, check_input

        verdict = check_input(user_prompt)
        if not verdict.blocked:
            return None

        note = block_message(verdict.category)
        logger.warning(
            "input guardrail blocked category=%s matched=%s task_id=%s",
            verdict.category, verdict.matched, self.execution.task_id,
        )
        self.trace.record(
            StepKind.GUARDRAIL,
            status=StepStatus.FAILED,
            error_code="GUARDRAIL_BLOCKED",
            error_message=verdict.reason,
            extra={
                "direction": "input",
                "category": verdict.category,
                "matched": list(verdict.matched),
            },
        )
        # 执行侧也要拦一道：模型可能不理会系统消息里的说明仍去调工具
        collection = getattr(self, "available_tools", None)
        if collection is not None and hasattr(collection, "guard_blocked"):
            collection.guard_blocked = True
        return note

    # -- 主循环（非流式） ---------------------------------------------------
    async def run(self, user_prompt: str = None) -> str:
        self.state = AgentState.RUNNING
        self.execution.mark_running()
        self.trace.start()
        # 清掉上一轮残留的事件（上一轮若异常退出，事件可能没被取走）
        self.pending_events = []
        if user_prompt:
            self.execution.current_input = user_prompt
            self.update_memory("user", user_prompt)
            await self.on_user_input(user_prompt)
            self.load_memory_context()
            # 阶段 4.7：输入护栏（命中不抛 500，转成系统消息让模型自己说明）
            guard_note = self._apply_input_guardrail(user_prompt)
            if guard_note:
                self.guard_note = guard_note

        try:
            with event_emitter(self._emit_event):
                while self.current_steps < self.max_steps and self.state != AgentState.FINISHED:
                    self._check_cancelled()
                    self._check_deadline()
                    self.current_steps += 1
                    self.execution.current_step = self.current_steps
                    step_result = await self.step()

                    if self.state == AgentState.WAITING_FOR_HUMAN:
                        self.execution.mark_waiting_for_human()
                        self.trace.finish("WAITING_FOR_HUMAN")
                        return step_result

                    if self.state == AgentState.FINISHED:
                        self.execution.mark_finished(step_result)
                        self.trace.finish("SUCCESS")
                        self.trace.final_answer = step_result
                        return step_result

                message = "已达到最大步数，对话结束"
                self.execution.mark_failed(str(ErrorCode.AGENT_MAX_STEPS), message)
                self.trace.finish("FAILED", error_code=str(ErrorCode.AGENT_MAX_STEPS), error_message=message)
                return message
        except AgentError as exc:
            self.state = AgentState.ERROR
            if exc.category == ErrorCategory.CANCELLED:
                self.execution.mark_cancelled(str(exc.code), exc.message)
            else:
                self.execution.mark_failed(str(exc.code), exc.message)
            self.trace.finish(
                "CANCELLED" if exc.category == ErrorCategory.CANCELLED else "FAILED",
                error_code=str(exc.code),
                error_message=exc.message,
            )
            self.trace.record(
                StepKind.ERROR,
                status=StepStatus.FAILED,
                error_code=str(exc.code),
                error_category=str(exc.category),
                error_message=exc.message,
            )
            return f"任务未能完成：{exc.message}"
        except Exception as exc:  # pragma: no cover - 兜底
            error = classify_exception(exc)
            self.state = AgentState.ERROR
            self.execution.mark_failed(str(error.code), error.message)
            self.trace.finish("FAILED", error_code=str(error.code), error_message=error.message)
            logger.exception("agent run failed unexpectedly")
            return f"任务未能完成：{error.message}"

    # -- 主循环（流式） -----------------------------------------------------
    async def run_stream(
        self,
        user_prompt: str = None,
        run_id: str | None = None,
        chat_id: str | None = None,
    ):
        """流式版主循环：把 think_stream 产出的 token 逐个 yield 出去。

        对外事件协议保持不变（前端 ai-love-uniapp 依赖）：
          {"type": "text", "content": str}
          {"type": "ask_human", "data": {...}}
          {"type": "done"}
        """
        self.state = AgentState.RUNNING
        self.execution.mark_running()
        self.trace.start()
        # 清掉上一轮残留的事件（上一轮若异常退出，事件可能没被取走）
        self.pending_events = []
        self.bind_context(conversation_id=chat_id)
        if run_id:
            self.execution.task_id = run_id
            self.trace.task_id = run_id
        if user_prompt:
            self.execution.current_input = user_prompt
            self.update_memory("user", user_prompt)
            await self.on_user_input(user_prompt)
            # 记忆上下文注入（阶段 2 修复：原先流式路径漏掉了这一步，
            # 导致 SSE 请求不加载长期记忆/客户上下文，而非流式路径却加载 ——
            # 两条路径行为不一致，且轨迹里没有 MEMORY_CONTEXT 步骤）。
            self.load_memory_context()
            # 阶段 4.7：护栏拦截说明注入（作为系统消息，见 _build_system_msgs）
            guard_note = self._apply_input_guardrail(user_prompt)
            if guard_note:
                self.guard_note = guard_note

        try:
            # --- 阶段 7：事件通道 -------------------------------------------
            # 工具（需要确认的写操作）通过 ContextVar 把 confirm 事件抛到这里，
            # 由主循环 yield 出去变成 SSE 的 confirm 事件。
            #
            # 为什么用"收集 + 主循环统一 yield"而不是"工具直接 yield"：
            # 工具是在 `act()` 里被 await 的，它拿不到外层生成器。
            # 用列表收集后由主循环吐出，是唯一不侵入工具接口的做法。
            with event_emitter(self._emit_event):
                while self.current_steps < self.max_steps and self.state != AgentState.FINISHED:
                    self._check_cancelled()
                    self._check_deadline()
                    self.current_steps += 1
                    self.execution.current_step = self.current_steps
                    self.tool_calls_buffer = []  # 每步重置

                    # think_stream 把文本 token 逐个 yield，这里直接转发成事件
                    async for token in self.think_stream():
                        yield {"type": "text", "content": token}

                    if self.tool_calls_buffer:  # 这步是要调工具
                        action_result = await self.act()
                        # 工具抛出的事件（confirm 等）在这一步之后统一吐出
                        for event in self._drain_events():
                            yield event
                        if self.state == AgentState.WAITING_FOR_HUMAN:
                            payload = json.loads(action_result.split("__ASK_HUMAN__:", 1)[1].strip())
                            if run_id and hasattr(self, "save_run_state"):
                                self.save_run_state(run_id, chat_id)
                            self.execution.mark_waiting_for_human()
                            self.trace.finish("WAITING_FOR_HUMAN")
                            yield {"type": "ask_human", "data": {
                                "question": payload.get("question"),
                                "options": payload.get("options", []),
                                "status": "WAITING",
                            }}
                            yield {"type": "done"}
                            return
                        if self.state == AgentState.FINISHED:
                            self.execution.mark_finished(action_result or "")
                            self.trace.finish("SUCCESS")
                            self.trace.final_answer = action_result
                            yield {"type": "done"}
                            return
                        # 否则继续循环（工具结果已入 memory）
                    else:  # 纯文本，token 已流完
                        self.state = AgentState.FINISHED
                        final = getattr(self, "last_step_answer", "") or ""
                        self.execution.mark_finished(final)
                        self.trace.finish("SUCCESS")
                        self.trace.final_answer = final
                        yield {"type": "done"}
                        return

            message = "已达到最大步数，对话结束"
            self.execution.mark_failed(str(ErrorCode.AGENT_MAX_STEPS), message)
            self.trace.finish("FAILED", error_code=str(ErrorCode.AGENT_MAX_STEPS), error_message=message)
            yield {"type": "text", "content": message}
            yield {"type": "done"}
        except AgentError as exc:
            self.state = AgentState.ERROR
            if exc.category == ErrorCategory.CANCELLED:
                self.execution.mark_cancelled(str(exc.code), exc.message)
            else:
                self.execution.mark_failed(str(exc.code), exc.message)
            self.trace.finish(
                "CANCELLED" if exc.category == ErrorCategory.CANCELLED else "FAILED",
                error_code=str(exc.code),
                error_message=exc.message,
            )
            logger.warning("agent stream aborted code=%s message=%s", exc.code, exc.message)
            yield {"type": "text", "content": f"任务未能完成：{friendly_user_message(exc)}"}
            yield {"type": "done"}
        except Exception as exc:  # pragma: no cover - 兜底
            error = classify_exception(exc)
            self.state = AgentState.ERROR
            self.execution.mark_failed(str(error.code), error.message)
            self.trace.finish("FAILED", error_code=str(error.code), error_message=error.message)
            logger.exception("agent stream failed unexpectedly")
            yield {"type": "text", "content": f"任务未能完成：{friendly_user_message(exc)}"}
            yield {"type": "done"}

    # -- 记忆 ---------------------------------------------------------------
    def update_memory(self, role: str, content: str):
        """往 memory 里加一条 Message。"""
        message = Message(role=role, content=content)
        self.memory.add_message(message)

    async def on_user_input(self, user_input: str) -> None:
        """收到用户输入时的钩子。

        默认空实现；第四阶段由 ToolCallAgent 覆写为「Skill 选择 + 加载」。
        放在这里（而不是直接写在 run 里）是为了保持 BaseAgent 与 Skill 系统的解耦：
        不接 Skill 的 Agent 行为完全不变。
        """
        return None

    # -- 记忆上下文（第六阶段） ---------------------------------------------
    def load_memory_context(self) -> str:
        """加载长期记忆 + 客户上下文。

        客户上下文 **always 注入**（阶段 1 起 Profile Provider 默认可插拔）；
        情景/语义记忆按预算截断。
        失败时降级为空上下文，不影响主链路。

        阶段 2：无论有没有 user_id、有没有召回内容，**都记录 MEMORY_CONTEXT
        步骤** —— 否则轨迹里无法区分"没加载"和"加载了但为空"。
        """
        user_id = self.execution.user_id
        if not user_id:
            self.memory_context = ""
            self.execution.memory_context = ""
            self.trace.memory_context_chars = 0
            self.trace.record(
                StepKind.MEMORY_CONTEXT,
                extra={"chars": 0, "skipped": True, "reason": "no_user_id"},
            )
            return self.memory_context

        try:
            context = self.memory_manager.build_context(user_id)
        except Exception:
            logger.exception("load memory context failed user_id=%s", user_id)
            self.memory_context = ""
            self.execution.memory_context = ""
            self.trace.memory_context_chars = 0
            self.trace.record(
                StepKind.MEMORY_CONTEXT,
                extra={"chars": 0, "degraded": True, "reason": "build_failed"},
            )
            return self.memory_context

        self.memory_context = context.text
        self.execution.memory_context = context.text[:2000]
        self.trace.memory_context_chars = len(context.text)
        # 阶段 2：**始终**记录 MEMORY_CONTEXT 步骤。
        # 原先只在 context.text 非空时记录，导致"没有长期记忆"时轨迹里
        # 看不到记忆加载这一步 —— 无法区分"没加载"和"加载了但为空"。
        self.trace.record(
            StepKind.MEMORY_CONTEXT,
            extra={
                "chars": len(context.text),
                "profile_keys": list(context.profile.keys()),
                "fact_count": len(context.facts),
                "summary_count": len(context.summaries),
                "degraded": context.degraded,
            },
        )
        return self.memory_context

    def _record_tool_call(
        self,
        tool_name: str,
        args_summary: str,
        result_summary: str,
        *,
        status: str = "OK",
        error: AgentError | None = None,
        elapsed_ms: float = 0.0,
        attempt: int = 1,
        tool_call_id: str | None = None,
    ) -> ToolCallRecord:
        """同时写入统一状态与 Trace。"""
        record = ToolCallRecord(
            tool_call_id=tool_call_id or "",
            tool_name=tool_name,
            args_summary=args_summary,
            result_summary=result_summary,
            status=status,
            error_code=str(error.code) if error else None,
            error_category=str(error.category) if error else None,
            error_message=error.message if error else None,
            elapsed_ms=elapsed_ms,
            attempt=attempt,
        )
        self.execution.add_tool_call(record)
        self.trace.record(
            StepKind.TOOL_CALL,
            status=StepStatus.OK if status == "OK" else StepStatus.FAILED,
            tool_name=tool_name,
            tool_args_summary=args_summary,
            tool_result_summary=result_summary,
            tool_call_id=record.tool_call_id,
            error_code=record.error_code,
            error_category=record.error_category,
            error_message=record.error_message,
            elapsed_ms=elapsed_ms,
        )
        return record

    def _check_tool_call_budget(self) -> None:
        """工具调用次数上限检查（超限直接终止任务）。"""
        if self.max_tool_calls is None:
            return
        if self.execution.tool_call_count >= self.max_tool_calls:
            from app.agent.exceptions import MaxToolCallsExceededError

            raise MaxToolCallsExceededError(
                f"工具调用次数已达上限 {self.max_tool_calls}"
            )

    # -- 运行态持久化（C1 修复） -------------------------------------------
    def restore_run_state(self, run_state: Any) -> None:
        """从 AgentRunState 恢复 memory / steps / state。

        原实现中 `resume_with_human_reply` 调用了本方法，但基类从未定义它，
        导致 ask_human 续跑链路 100% 抛 AttributeError（审查报告 C1）。
        """
        self.memory.messages = list(getattr(run_state, "memory", []) or [])
        self.current_steps = int(getattr(run_state, "steps", 0) or 0)
        restored_state = getattr(run_state, "state", None)
        if restored_state is not None:
            self.state = restored_state
        self.execution.current_step = self.current_steps

        # pending_tool_calls 以 dict 形式持久化（ToolCall.model_dump()），这里还原成模型对象
        pending: list[ToolCall] = []
        for call in list(getattr(run_state, "pending_tool_calls", []) or []):
            function = call.get("function") or {}
            pending.append(
                ToolCall(
                    id=str(call.get("id", "")),
                    type="function",
                    function=Function(
                        name=str(function.get("name", "")),
                        arguments=str(function.get("arguments", "{}")),
                    ),
                )
            )
        self.pending_tool_calls = pending
        self.tool_calls_buffer = list(pending)

    @abstractmethod
    async def step(self) -> str:
        """子类实现：think + act"""
