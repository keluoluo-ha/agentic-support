"""AgentRunner：Agent 执行的统一入口。

阶段 2 新增。

背景
----
改造前 `manus_controller.chat_stream` 一个函数里塞了 5 件事：

    1. 构造 Agent
    2. 构造 Harness
    3. 任务落库
    4. SSE 事件转换
    5. 结束持久化（trace / task / memory）

问题：

- **无法复用** —— 任何新的接入方（CLI、消息队列消费者、Webhook）
  都要把这段逻辑抄一遍，抄歪了没人发现；
- **无法测试** —— 逻辑埋在 HTTP handler 里，单测要么走 TestClient 走完整链路，
  要么就只能测不到；
- **历史对话没接上** —— 每次请求都是全新的 Agent，模型看不到上一轮说了什么，
  用户被迫每轮重新描述问题；
- **角色参数不可信** —— `?role=admin` 直接拿到 admin 工具集。

AgentRunner 把上面 5 件事收敛到一处，并补上历史对话加载/写回。

多轮上下文怎么做的
------------------
按 ``chatId`` 从 ``chat_message`` 表读最近 N 轮，注入 Agent 的短期记忆；
请求结束时把本轮的用户消息与最终回复写回。

> 用的是**已有的短期记忆**（``BudgetedMemory``），不是长期记忆表 ——
> 长期记忆存的是"稳定偏好"，而多轮对话上下文是"本次会话的最近内容"，
> 两者语义不同，混在一起会导致上下文被截断得莫名其妙。

安全：角色固定
--------------
``role`` 参数**不再**从请求里取。鉴权接入前，所有外部请求一律按
最低权限（``customer``）执行。这是刻意的取舍：

    鉴权未接入 → 任何"从请求参数取权限"的做法都是越权入口

真正需要更高权限的调用方（内部服务、坐席工作台）走进程内调用，
直接传 ``role=`` 给 AgentRunner，不经过 HTTP 参数。
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from app.agent.context import execution_context
from app.agent.customer_service_agent import CustomerServiceAgent
from app.agent.factory import AgentFactory
from app.agent.harness import AgentHarness, HarnessLimits
from app.agent.task_store import AgentTaskStore
from app.agent.trace import StepKind, hash_prompt
from app.agent.trace_store import AgentTraceStore
from app.guardrails import block_message, check_input
from app.ports.request_context import RequestContext, request_context
from app.schema import Message
from app.tools.registry import DEFAULT_ROLE

logger = logging.getLogger(__name__)

# 默认执行上限：集中在这里，便于统一调参
DEFAULT_LIMITS = HarnessLimits(
    max_steps=10,
    max_tool_calls=20,
    tool_timeout=30.0,
    total_timeout=120.0,
)

# 加载历史对话的最大轮数（1 轮 = 1 条用户消息 + 1 条助手回复）
DEFAULT_HISTORY_ROUNDS = 6

# 历史对话的消息条数上限（= 轮数 * 2）
DEFAULT_HISTORY_MESSAGES = DEFAULT_HISTORY_ROUNDS * 2


@dataclass
class RunRequest:
    """一次 Agent 执行请求。"""

    message: str
    conversation_id: str | None = None
    user_id: str | None = None
    run_id: str | None = None
    # 角色：**不来自 HTTP 参数**。见模块 docstring 的安全说明。
    role: str = DEFAULT_ROLE
    # 是否加载/写回历史对话
    load_history: bool = True
    history_rounds: int = DEFAULT_HISTORY_ROUNDS
    # 是否写回长期记忆
    persist_memory: bool = True


@dataclass
class RunResult:
    """一次执行的最终结果（用于非流式调用方）。"""

    run_id: str
    status: str
    answer: str = ""
    agent: CustomerServiceAgent | None = None
    harness: AgentHarness | None = None
    error: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class AgentRunner:
    """Agent 执行的统一入口。

    职责：
    - 构造 Agent（按角色装配工具集）与 Harness；
    - 设置 ContextVar 执行上下文（task_id / user_id / root_task_id）；
    - 加载历史对话到短期记忆；
    - 把 Agent 事件转换成统一的事件字典；
    - 结束时持久化 trace / task / memory，并写回历史对话。

    用法（流式）::

        runner = AgentRunner()
        async for event in runner.run_stream(RunRequest(message="...")):
            ...

    用法（非流式）::

        result = await runner.run(RunRequest(message="..."))
    """

    def __init__(
        self,
        *,
        agent_factory=None,
        limits: HarnessLimits = DEFAULT_LIMITS,
        default_role: str = DEFAULT_ROLE,
    ) -> None:
        """参数
            agent_factory: 构造 Agent 的工厂 ``() -> Agent``。
                           默认走 `AgentFactory` 按配置装配。
            limits: Harness 执行上限。
            default_role: 默认角色（最低权限）。
        """
        self._agent_factory = agent_factory
        self.limits = limits
        self.default_role = default_role
        # 阶段 3.1：默认 Agent 工厂（按配置装配工具/提示词/Skill）
        self._default_factory = AgentFactory()
        # 活跃任务句柄：支持「用户主动终止」（进程内；多副本部署需换 Redis）
        self._active: dict[str, AgentHarness] = {}

    # -- 内部 ---------------------------------------------------------------
    def register_active(self, run_id: str, harness: AgentHarness) -> None:
        """登记一个正在执行的任务（供 cancel 使用）。"""
        self._active[run_id] = harness

    def unregister_active(self, run_id: str) -> None:
        """注销一个已结束的任务。"""
        self._active.pop(run_id, None)

    def persist_trace(self, agent) -> None:
        """把执行轨迹落库（对外暴露，供 controller 续跑路径复用）。"""
        self._persist_trace(agent)

    def persist_task(self, agent, status: str) -> None:
        """把任务状态落库（对外暴露，供 controller 续跑路径复用）。"""
        self._persist_task(agent, status)

    def _build_agent(self, request: RunRequest):
        """按请求构造 Agent。

        阶段 3.1：走 `AgentFactory` 按配置装配（工具集 / 提示词 / Skill 都不再
        硬编码在 `CustomerServiceAgent.__init__` 里）。

        `agent_factory` 参数优先 —— 测试用它注入可控 Agent。
        """
        if self._agent_factory is not None:
            return self._agent_factory()
        return self._default_factory.create(role=request.role or self.default_role)

    @staticmethod
    def _persist_trace(agent) -> None:
        """把执行轨迹落库（best-effort，失败不影响返回）。"""
        try:
            AgentTraceStore.save(agent.trace, agent.execution)
        except Exception:  # pragma: no cover
            logger.exception("persist trace failed task_id=%s", agent.trace.task_id)

    @staticmethod
    def _persist_task(agent, status: str) -> None:
        """把任务状态落库（best-effort）。"""
        try:
            AgentTaskStore.update(
                agent.execution.task_id,
                status=status,
                current_step=agent.execution.current_step,
                total_tokens=agent.execution.total_tokens,
                elapsed_ms=agent.execution.elapsed_ms,
                error_code=agent.execution.error_code,
                error_message=agent.execution.error_message,
                result_summary=(agent.execution.final_result or "")[:500] or None,
            )
        except Exception:  # pragma: no cover
            logger.exception("persist task failed task_id=%s", agent.execution.task_id)

    @staticmethod
    def _persist_memory(agent) -> None:
        """把本次会话的结论写回长期记忆（best-effort）。

        写回内容：
        - 情景记忆：本次对话的最终回复摘要；
        - 语义事实：从本次对话里抽取的稳定事实。

        摘要用最终回复的前 500 字（不引入额外的 LLM 摘要调用 ——
        真实调用有成本且当前 DashScope 账期不稳定，规则版足够可靠）。
        """
        user_id = agent.execution.user_id
        conversation_id = agent.execution.conversation_id
        if not user_id:
            return

        result = (agent.execution.final_result or "").strip()
        if not result:
            return

        try:
            results = agent.memory_manager.persist_session(
                user_id,
                conversation_id,
                summary=result[:500],
                task_id=agent.execution.task_id,
                topics=[s.name for s in agent.execution.loaded_skills] or None,
                importance=4 if agent.execution.tool_call_count else 3,
            )
            # 阶段 3.3：治理结果记进 Trace —— "为什么这句话没被记住"可追溯
            if results:
                agent.trace.record(
                    StepKind.MEMORY_PERSIST,
                    extra={
                        "results": [r.to_dict() for r in results],
                        "accepted": sum(1 for r in results if r.accepted),
                        "rejected": sum(1 for r in results if not r.accepted),
                    },
                )
        except Exception:  # pragma: no cover
            logger.exception("persist long-term memory failed user_id=%s", user_id)

    # -- 历史对话 -----------------------------------------------------------
    @staticmethod
    def _load_history(agent, conversation_id: str | None, max_messages: int) -> int:
        """把最近 N 轮历史对话注入 Agent 的短期记忆。

        返回注入的消息条数（0 表示没有历史或加载失败）。

        失败时静默降级 —— 历史缺失不该让整个请求失败。
        """
        if not conversation_id or max_messages <= 0:
            return 0
        try:
            from app.chatmemory.MySQLChatMemory import MySqlChatMemory

            history = MySqlChatMemory(session_id=conversation_id)
            messages = list(history.messages)
        except Exception:
            logger.exception("load chat history failed conversation_id=%s", conversation_id)
            return 0

        if not messages:
            return 0

        # 只取最近 max_messages 条，并保持时间顺序
        recent = messages[-max_messages:]
        injected = 0
        for msg in recent:
            # LangChain 消息用 .type 标识角色（human / ai / system / tool）
            role = getattr(msg, "type", None)
            content = getattr(msg, "content", "") or ""
            if not content:
                continue
            # 只注入 human / ai 两类，纯工具消息不入上下文
            if role == "human":
                normalized_role = "user"
            elif role == "ai":
                normalized_role = "assistant"
            else:
                continue
            agent.memory.add_message(Message(role=normalized_role, content=content))
            injected += 1
        return injected

    @staticmethod
    def _save_history(agent, conversation_id: str | None) -> bool:
        """把本轮的用户消息与最终回复写回历史对话表。

        失败时静默降级 —— 写回失败不该让用户看到错误。
        """
        if not conversation_id:
            return False
        user_message = (agent.execution.current_input or "").strip()
        final_answer = (agent.execution.final_result or "").strip()
        if not user_message and not final_answer:
            return False

        try:
            from langchain_core.messages import AIMessage, HumanMessage

            from app.chatmemory.MySQLChatMemory import MySqlChatMemory

            history = MySqlChatMemory(session_id=conversation_id)
            if user_message:
                history.add_message(HumanMessage(content=user_message))
            if final_answer:
                history.add_message(AIMessage(content=final_answer))
            return True
        except Exception:
            logger.exception("save chat history failed conversation_id=%s", conversation_id)
            return False

    def _attach_prompt_hashes(self, agent) -> None:
        """把提示词哈希写进 Trace。

        优先用 `AgentFactory` 的哈希（它知道用了哪几条提示词）；
        Factory 不可用时退回按 Agent 实际持有的提示词内容现算 ——
        保证"无论走哪条装配路径，Trace 里都有哈希"。
        """
        attach = getattr(agent, "attach_prompt_hashes", None)
        if attach is None:
            return
        try:
            hashes = self._default_factory.prompt_hashes()
        except Exception:
            logger.exception("read prompt hashes failed")
            hashes = {}
        if not hashes:
            hashes = {
                "system": hash_prompt(getattr(agent, "system_prompt", "")),
                "next_step": hash_prompt(getattr(agent, "next_prompt", "")),
                "rereading": hash_prompt(getattr(agent, "rereading_prompt", "")),
            }
        attach(hashes)

    # -- 护栏（阶段 4.7） ---------------------------------------------------
    # 护栏的实际执行在 `BaseAgent._apply_input_guardrail` ——
    # 放在 Agent 层而不是 Runner 层，保证"绕过 Runner 直接调 agent.run()"
    # 也受保护。这里只保留 Runner 的调用入口。

    # -- 请求上下文（阶段 4.1） ---------------------------------------------
    @staticmethod
    def _attach_request_context(agent, request: RunRequest, run_id: str) -> RequestContext:
        """构造并注入可信的请求上下文。

        user_id / role 来自 HTTP 层（**不来自模型，也不来自不可信参数**），
        业务工具据此做归属校验。
        """
        ctx = RequestContext(
            user_id=request.user_id,
            role=request.role or DEFAULT_ROLE,
            conversation_id=request.conversation_id,
            task_id=run_id,
            root_task_id=run_id,
        )
        collection = getattr(agent, "available_tools", None)
        if collection is not None and hasattr(collection, "set_request_context"):
            collection.set_request_context(ctx)
        return ctx

    # -- 对外 ---------------------------------------------------------------
    async def _run_events(self, request: RunRequest, sink: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        """执行一次 Agent，产出统一事件流。

        事件格式（与 SSE 层解耦，controller 只做协议转换）::

            {"type": "text", "content": str}
            {"type": "ask_human", "data": {...}}
            {"type": "done", "status": str}

        ``sink`` 用于回传 Agent / Harness 实例（调用方可能需要读 Trace）。
        """
        run_id = request.run_id or str(uuid.uuid4())
        agent = self._build_agent(request)
        sink["agent"] = agent
        # 阶段 3.1：把提示词哈希记进 Trace（事后核对用的是哪版提示词）
        self._attach_prompt_hashes(agent)
        agent.bind_context(
            conversation_id=request.conversation_id,
            user_id=request.user_id,
            task_id=run_id,
        )
        # 阶段 4.1：注入可信请求上下文（业务工具据此做归属校验）
        self._attach_request_context(agent, request, run_id)

        harness = AgentHarness(agent, self.limits)
        sink["harness"] = harness
        agent.attach_harness(harness)
        self._active[run_id] = harness

        AgentTaskStore.create(
            run_id,
            conversation_id=request.conversation_id,
            user_id=request.user_id,
            agent_name=agent.name,
            status="RUNNING",
        )

        # 阶段 2：整条调用链共享同一份执行上下文
        #   工具、持久化层、子 Agent 都能直接读到，无需层层传参。
        with execution_context(
            task_id=run_id,
            user_id=request.user_id,
            conversation_id=request.conversation_id,
            root_task_id=run_id,  # Single Agent 模式：根任务 == 当前任务
            agent_name=agent.name,
        ):
            if request.load_history:
                injected = self._load_history(
                    agent,
                    request.conversation_id,
                    request.history_rounds * 2,
                )
                if injected:
                    logger.info(
                        "loaded history conversation_id=%s messages=%s",
                        request.conversation_id,
                        injected,
                    )

            try:
                async for event in harness.run_stream(
                    request.message,
                    run_id=run_id,
                    chat_id=request.conversation_id,
                ):
                    yield event
            finally:
                self._active.pop(run_id, None)
                self._persist_trace(agent)
                self._persist_task(agent, str(agent.execution.status))
                if request.persist_memory:
                    self._persist_memory(agent)
                self._save_history(agent, request.conversation_id)

    async def run_stream(self, request: RunRequest) -> AsyncIterator[dict[str, Any]]:
        """执行一次 Agent，产出统一事件流。"""
        async for event in self._run_events(request, {}):
            yield event

    async def run(self, request: RunRequest) -> RunResult:
        """非流式执行一次 Agent（把事件流收敛成最终结果）。"""
        answer_parts: list[str] = []
        status = "FINISHED"
        sink: dict[str, Any] = {}
        async for event in self._run_events(request, sink):
            if event["type"] == "text":
                answer_parts.append(event["content"])
            elif event["type"] == "done":
                status = event.get("status", "FINISHED")
        return RunResult(
            run_id=request.run_id or "",
            status=status,
            answer="".join(answer_parts),
            agent=sink.get("agent"),
            harness=sink.get("harness"),
        )
    # -- 任务取消 -----------------------------------------------------------
    def cancel(self, run_id: str) -> bool:
        """主动终止一个正在执行的任务。"""
        harness = self._active.get(run_id)
        if harness is None:
            return False
        harness.cancel()
        AgentTaskStore.update(run_id, status="CANCELLED")
        return True

    def is_active(self, run_id: str) -> bool:
        """任务是否正在执行。"""
        return run_id in self._active


# 全局默认 Runner —— controller 与其它接入方共用
_default_runner: AgentRunner | None = None


def get_agent_runner() -> AgentRunner:
    """获取全局默认 AgentRunner。"""
    global _default_runner
    if _default_runner is None:
        _default_runner = AgentRunner()
    return _default_runner
