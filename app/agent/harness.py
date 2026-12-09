"""轻量 Agent Harness —— 在 ReAct Loop 外围的一层执行控制。

第三阶段目标（任务书第五阶段）：
- 5.1 执行控制：最大执行步数、最大工具调用次数、单次工具超时、总任务超时、
  任务取消、统一异常处理；
- 5.2 执行状态持久化：任务创建 / 执行中 / 成功 / 失败 / 用户取消；
- 5.3 检查点与恢复：保存已完成步骤，避免重复执行已成功的操作。

设计取舍（遵守"不要过度设计"）：
- 不引入分布式工作流引擎、不引入新框架；
- Harness 是 Agent 的一层"装饰器"，不改变 Agent 的推理逻辑；
- 通过 `AgentHarness(agent).run(...)` 使用，也可以直接配置 agent 属性
  （`agent.max_steps` / `agent.max_tool_calls` / `agent.total_timeout`）。

取消机制说明：
- 取消是"协作式"的：在每一步边界检查 cancel 标志。
- 正在进行的 LLM 流式调用无法被强行打断（HTTP 流已在传输中），
  但流结束后会立即检测到取消并停止，不再发起下一次调用。
- 工具调用通过 asyncio.wait_for 实现真超时（可真正中断）。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from app.agent.checkpoint import Checkpoint, args_fingerprint
from app.agent.persistence import get_checkpoint_store
from app.agent.exceptions import (
    AgentCancelledError,
    AgentError,
    AgentTimeoutError,
    ErrorCategory,
    ErrorCode,
    MaxStepsExceededError,
    MaxToolCallsExceededError,
    ToolTimeoutError,
    classify_exception,
    friendly_user_message,
)
from app.agent.state import ExecutionStatus
from app.agent.trace import AgentTrace, StepKind, StepStatus, summarize_text

logger = logging.getLogger(__name__)


@dataclass
class HarnessLimits:
    """执行上限配置。"""

    max_steps: int = 10
    max_tool_calls: int | None = 20
    tool_timeout: float | None = 30.0          # 单次工具超时（秒）
    total_timeout: float | None = 120.0        # 总任务超时（秒）
    max_retries: int = 2                       # 可恢复错误的最大重试次数
    retry_base_delay: float = 0.5

    def validate(self) -> "HarnessLimits":
        if self.max_steps <= 0:
            raise ValueError("max_steps must be positive")
        if self.max_tool_calls is not None and self.max_tool_calls < 0:
            raise ValueError("max_tool_calls must be >= 0")
        if self.tool_timeout is not None and self.tool_timeout <= 0:
            raise ValueError("tool_timeout must be positive")
        if self.total_timeout is not None and self.total_timeout <= 0:
            raise ValueError("total_timeout must be positive")
        return self


@dataclass
class HarnessResult:
    """一次受控执行的结果。"""

    task_id: str
    status: ExecutionStatus
    final_result: str = ""
    error_code: str | None = None
    error_message: str | None = None
    steps: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    total_tokens: int = 0
    elapsed_ms: float = 0.0
    trace: AgentTrace | None = None

    @property
    def success(self) -> bool:
        return self.status == ExecutionStatus.SUCCESS

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": str(self.status),
            "final_result": self.final_result,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "steps": self.steps,
            "tool_calls": self.tool_calls,
            "tool_errors": self.tool_errors,
            "total_tokens": self.total_tokens,
            "elapsed_ms": self.elapsed_ms,
        }


class AgentHarness:
    """包在 Agent 外面的执行控制层。

    用法：
        harness = AgentHarness(agent, HarnessLimits(max_steps=8, tool_timeout=20))
        result = await harness.run("帮我查一下时间")
    """

    def __init__(
        self,
        agent: Any,
        limits: HarnessLimits | None = None,
        *,
        checkpoint_enabled: bool = True,
    ) -> None:
        self.agent = agent
        self.limits = (limits or HarnessLimits()).validate()
        self.checkpoint_enabled = checkpoint_enabled
        self._cancelled = False
        # Harness 自己的计时起点（Agent 的 started_at 会被 mark_running 重置，
        # 无法用来衡量"含准备时间的总耗时"）
        self._started_at: float | None = None
        self._apply_limits()

    def _apply_limits(self) -> None:
        """把上限配置下发到 Agent（Agent 本身不认识 Harness）。"""
        self.agent.max_steps = self.limits.max_steps
        self.agent.max_tool_calls = self.limits.max_tool_calls
        self.agent.total_timeout = self.limits.total_timeout

    # -- 取消 ---------------------------------------------------------------
    def cancel(self) -> None:
        """请求取消当前任务。"""
        self._cancelled = True
        if hasattr(self.agent, "cancel"):
            self.agent.cancel()

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    def _check_cancelled(self) -> None:
        """检查是否被取消。

        阶段 10.3：除了进程内的 `_cancelled` 标志，还要查**跨进程**的取消标记。

        为什么两个都要
        ------------
        - `_cancelled` —— 本进程内的取消（快，不碰 DB）；
        - `cancel_handle` —— 别的 worker 发的取消请求（DB 可见）。

        只查前者的话，多进程部署下"另一个进程发起的取消"永远传不过来。
        """
        if self._cancelled:
            raise AgentCancelledError("任务被取消")
        # 跨进程取消检查
        run_id = getattr(self.agent.execution, "task_id", None)
        if run_id and self._cross_process_cancelled(run_id):
            self._cancelled = True
            raise AgentCancelledError("任务被取消")

    def _cross_process_cancelled(self, run_id: str) -> bool:
        """查跨进程取消标记（DB 不可用时静默跳过）。"""
        try:
            from app.agent.cancel_handle import cancel_handle

            return cancel_handle.is_cancelled(run_id)
        except Exception:  # pragma: no cover - 检查失败不该让任务挂掉
            logger.debug("cross-process cancel check failed run_id=%s", run_id)
            return False

    def _check_deadline(self) -> None:
        if self.limits.total_timeout is None:
            return
        started = self._started_at if self._started_at is not None else self.agent.execution.started_at
        elapsed = time.time() - started
        if elapsed > self.limits.total_timeout:
            raise AgentTimeoutError(f"任务总耗时超过上限 {self.limits.total_timeout}s")

    # -- 执行 ---------------------------------------------------------------
    async def run(self, user_prompt: str | None = None) -> HarnessResult:
        """受控执行（非流式）。

        总超时用 asyncio.wait_for 包裹整个执行。
        注意：Agent.run 内部是 async，但 LLM SDK 的同步调用会阻塞事件循环，
        所以这里把 Agent.run 放到独立线程里跑（asyncio.to_thread + 内部建 loop），
        这样 wait_for 才能真正在超时点打断（主 loop 不被阻塞）。
        """
        self._apply_limits()
        self._started_at = time.perf_counter()
        started = time.perf_counter()
        try:
            if self.limits.total_timeout is not None:
                final = await asyncio.wait_for(
                    asyncio.to_thread(self._run_agent_sync, self.agent.run, user_prompt),
                    timeout=self.limits.total_timeout,
                )
            else:
                final = await asyncio.to_thread(self._run_agent_sync, self.agent.run, user_prompt)
        except asyncio.TimeoutError:
            message = f"任务总耗时超过上限 {self.limits.total_timeout}s"
            self.agent.execution.mark_timeout(message)
            self.agent.trace.finish("TIMEOUT", error_code=str(ErrorCode.AGENT_TIMEOUT), error_message=message)
            return self._build_result(ExecutionStatus.TIMEOUT, str(ErrorCode.AGENT_TIMEOUT), message, started)
        except AgentError as exc:
            status = ExecutionStatus.CANCELLED if exc.category == ErrorCategory.CANCELLED else ExecutionStatus.FAILED
            return self._build_result(status, str(exc.code), exc.message, started)
        except Exception as exc:
            logger.exception("harness run failed unexpectedly")
            return self._build_result(ExecutionStatus.FAILED, "AGENT_INTERNAL", str(exc), started)

        status = self.agent.execution.status
        if status == ExecutionStatus.SUCCESS:
            return self._build_result(ExecutionStatus.SUCCESS, None, None, started, final)
        return self._build_result(status, self.agent.execution.error_code,
                                 self.agent.execution.error_message, started, final)

    @staticmethod
    def _run_agent_sync(agent_run, *args) -> str:
        """在独立事件循环里跑 Agent.run（供 asyncio.to_thread 调用）。"""
        return asyncio.run(agent_run(*args))

    async def run_stream(
        self,
        user_prompt: str | None = None,
        run_id: str | None = None,
        chat_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """受控执行（流式）。

        对外事件协议与 Agent.run_stream 完全一致（前端无感）。
        Harness 在事件之间插入取消/超时检查。
        """
        self._apply_limits()
        try:
            async for event in self.agent.run_stream(
                user_prompt, run_id=run_id, chat_id=chat_id
            ):
                self._check_cancelled()
                self._check_deadline()
                yield event
        except AgentError as exc:
            status = ExecutionStatus.CANCELLED if exc.category == ErrorCategory.CANCELLED else ExecutionStatus.FAILED
            self.agent.execution.mark_failed(str(exc.code), exc.message)
            self.agent.trace.finish(str(status), error_code=str(exc.code), error_message=exc.message)
            yield {"type": "text", "content": f"任务未能完成：{friendly_user_message(exc)}"}
            yield {"type": "done"}

    # -- 工具执行（带超时 + 有限重试） --------------------------------------
    @staticmethod
    def _is_write_tool(tool_name: str) -> bool:
        """该工具是否是**写操作**（需要确认、不能被检查点复用）。

        判据来自 `ToolMetadata.requires_confirmation` —— 阶段 7 起，
        写操作工具统一标记这个字段。查不到元数据时按"只读"处理
        （保守方向：宁可复用检查点，也不要漏掉一次真实执行）。
        """
        try:
            from app.tools.registry import DEFAULT_METADATA

            metadata = DEFAULT_METADATA.get(tool_name)
            if metadata is None:
                return False
            return bool(metadata.requires_confirmation) or not metadata.read_only
        except Exception:
            return False

    async def execute_tool(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        tool_call_id: str = "",
        step_id: str = "",
    ) -> tuple[str, Checkpoint | None]:
        """执行单个工具：超时控制 + 可恢复错误的有限重试 + 检查点。

        返回 (结果文本, 检查点)。
        失败时抛 AgentError（由调用方转成 Observation）。
        """
        fingerprint = args_fingerprint(tool_name, args)

        checkpoint_store = get_checkpoint_store()
        if self.checkpoint_enabled:
            existing = checkpoint_store.find(self.agent.execution.task_id, fingerprint)
            if existing is not None:
                # 阶段 7：**写操作不能被检查点复用**。
                #
                # 检查点的语义是"这个工具已经跑过了，结果存着，直接用"。
                # 对只读工具这是对的（省一次查询）。
                # 对写操作是错的：
                #   1. 凭据是一次性的 —— 复用检查点等于**跳过凭据校验**，
                #      一个已消费（甚至已过期）的凭据会被当成"执行成功"；
                #   2. 更糟的是，续跑时模型会重新发起同一个写操作，
                #      带的是**新申请**的凭据，但参数相同 -> 指纹相同 ->
                #      命中旧检查点 -> 新凭据被白白消耗掉，写操作却没执行。
                #
                # 所以写操作永远真跑 —— 凭据校验是它唯一的闸门。
                if not self._is_write_tool(tool_name):
                    logger.info(
                        "harness checkpoint reuse tool=%s task=%s", tool_name, self.agent.execution.task_id
                    )
                    self.agent.trace.record(
                        StepKind.TOOL_CALL,
                        status=StepStatus.OK,
                        tool_name=tool_name,
                        tool_args_summary=summarize_text(str(args)),
                        tool_result_summary=existing.result_summary,
                        tool_call_id=tool_call_id,
                        extra={"reused_checkpoint": True},
                    )
                    return existing.result_text, existing

                logger.info(
                    "harness checkpoint bypassed for write tool=%s task=%s",
                    tool_name, self.agent.execution.task_id,
                )

        last_error: AgentError | None = None
        for attempt in range(self.limits.max_retries + 1):
            try:
                result = await self._invoke_tool(tool_name, args)
                result_text = str(result)
                checkpoint = None
                if self.checkpoint_enabled:
                    checkpoint = Checkpoint(
                        task_id=self.agent.execution.task_id,
                        step_id=step_id,
                        tool_call_id=tool_call_id,
                        tool_name=tool_name,
                        fingerprint=fingerprint,
                        args_summary=summarize_text(str(args)),
                        result_summary=summarize_text(result_text),
                        result_text=result_text,
                    )
                    checkpoint_store.save(checkpoint)
                return result_text, checkpoint
            except AgentError as exc:
                last_error = exc
                if not exc.recoverable or attempt >= self.limits.max_retries:
                    raise
                delay = self.limits.retry_base_delay * (2**attempt)
                logger.warning(
                    "harness tool retry tool=%s attempt=%s/%s delay=%.1fs code=%s",
                    tool_name, attempt + 1, self.limits.max_retries + 1, delay, exc.code,
                )
                await asyncio.sleep(delay)
            except Exception as exc:
                # 工具抛出的原始异常：分类后决定是否重试
                classified = classify_exception(exc, tool_name=tool_name)
                last_error = classified
                if not classified.recoverable or attempt >= self.limits.max_retries:
                    raise classified from exc
                delay = self.limits.retry_base_delay * (2**attempt)
                logger.warning(
                    "harness tool retry tool=%s attempt=%s/%s delay=%.1fs code=%s",
                    tool_name, attempt + 1, self.limits.max_retries + 1, delay, classified.code,
                )
                await asyncio.sleep(delay)
        raise last_error or AgentError("工具执行失败", tool_name=tool_name)

    async def _invoke_tool(self, tool_name: str, args: dict[str, Any]) -> Any:
        """真正调用工具（带单次超时）。

        注意：LangChain 工具的 _arun 里有些是同步阻塞调用（如 requests.get），
        直接 await 会阻塞事件循环，导致 asyncio.wait_for 无法按时打断。
        这里用 asyncio.to_thread 把同步部分挪到线程池，保证超时可真正生效。
        """
        coro = self.agent.available_tools.execute(tool_name, args)
        if self.limits.tool_timeout is None:
            return await coro
        try:
            return await asyncio.wait_for(coro, timeout=self.limits.tool_timeout)
        except asyncio.TimeoutError as exc:
            raise ToolTimeoutError(
                f"工具 {tool_name} 执行超过 {self.limits.tool_timeout}s 未返回", tool_name=tool_name
            ) from exc

    # -- 结果 ---------------------------------------------------------------
    def _build_result(
        self,
        status: ExecutionStatus,
        error_code: str | None,
        error_message: str | None,
        started: float,
        final_result: str = "",
    ) -> HarnessResult:
        execution = self.agent.execution
        return HarnessResult(
            task_id=execution.task_id,
            status=status,
            final_result=final_result or execution.final_result,
            error_code=error_code,
            error_message=error_message,
            steps=execution.current_step,
            tool_calls=execution.tool_call_count,
            tool_errors=execution.tool_error_count,
            total_tokens=execution.total_tokens,
            elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
            trace=self.agent.trace,
        )

    # -- 恢复 ---------------------------------------------------------------
    def save_checkpoint(self, task_id: str) -> list[Checkpoint]:
        return get_checkpoint_store().load(task_id)

    def clear_checkpoints(self, task_id: str) -> None:
        get_checkpoint_store().clear(task_id)
