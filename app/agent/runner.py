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
from app.agent.exceptions import friendly_user_message
from app.agent.task_store import AgentTaskStore
from app.agent.trace import AgentTrace, StepKind, hash_prompt
from app.agent.trace_store import AgentTraceStore
from app.agent.run_state_store import AgentRunState, run_state_store
from app.guardrails import block_message, check_input
from app.ports.request_context import RequestContext, request_context
from app.schema import AgentState, Message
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


# 运行模式常量（阶段 6）
MODE_SINGLE = "single"
MODE_MULTI = "multi"
VALID_MODES = (MODE_SINGLE, MODE_MULTI)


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
    # 运行模式（阶段 6）："single"（默认）| "multi" | None（未传）
    #
    # **不传时行为与改造前完全一致**（single）—— 这是任务书的硬要求。
    # None 表示"未传"，与显式 "single" 不同：
    # 未传时 Runner 会看跨域信号决定，显式 single 则强制单 Agent。
    mode: str | None = MODE_SINGLE
    # 跨域信号（阶段 3.2 的 Skill 选择结果）：为 True 时自动切 Multi
    is_cross_domain: bool = False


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
    def resolve_mode(self, request: RunRequest) -> str:
        """决定这次执行走哪个模式。

        优先级（**显式优先**）：
        1. 请求显式指定 `mode=multi` -> Multi
        2. 请求显式指定 `mode=single` -> Single（**显式 single 优先于跨域信号**）
        3. 未指定 + 跨域信号 -> Multi
        4. 未指定 + 无跨域信号 -> Single（默认，行为与改造前一致）

        为什么"显式 single 优先"：跨域自动切换是**启发式**，
        它会误判；而调用方明确说"用 Single"时，应当尊重调用方 ——
        否则用户无法关掉这个行为。
        """
        mode = (request.mode or "").strip().lower()
        if mode == MODE_MULTI:
            return MODE_MULTI
        if mode == MODE_SINGLE:
            return MODE_SINGLE
        if request.is_cross_domain or self._detect_cross_domain(request.message):
            logger.info("auto switching to multi mode (cross domain signal)")
            return MODE_MULTI
        return MODE_SINGLE

    @staticmethod
    def _detect_cross_domain(message: str) -> bool:
        """用 Skill 的规则通道判断"是不是跨域问题"。

        阶段 3.2 的跨域识别原本发生在 Agent 跑起来之后
        （`execution.is_cross_domain`），那时已经用的是 Single 路径 ——
        要切 Multi 就必须**在执行前**判断，所以这里独立调一次规则通道。

        走规则通道（零 LLM 调用）：路由判断不该有额外的模型开销与延迟。
        规则不可用时返回 False（保守走 Single）。
        """
        try:
            from app.skills.registry import get_customer_service_registry
            from app.skills.selector import SkillSelector

            selector = SkillSelector(get_customer_service_registry(), use_llm=False)
            domains = selector.detect_domains(message or "")
            return len(domains) >= 2
        except Exception:
            logger.exception("cross domain detection failed, falling back to single")
            return False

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
        mode = self.resolve_mode(request)
        if mode == MODE_MULTI:
            async for event in self._run_multi_events(request):
                yield event
            return
        async for event in self._run_events(request, {}):
            yield event

    # -- Multi 模式（阶段 6） ------------------------------------------------
    async def _run_multi_events(
        self, request: RunRequest
    ) -> AsyncIterator[dict[str, Any]]:
        """Multi-Agent 模式：Supervisor 调度业务 Agent。

        与 Single 模式的差别只在**谁来回答**：
        - Single：CustomerServiceAgent 直接答；
        - Multi：Supervisor 路由 → 子 Agent 执行 → 整合成最终回复。

        事件协议**只新增、不改旧**：
        - `plan` / `agent` 是阶段 6 新增的事件类型；
        - `text` / `done` 的格式与原来完全一致（前端无感）。
        """
        from app.agents.supervisor import SupervisorAgent
        from app.agent.trace import AgentTrace

        run_id = request.run_id or str(uuid.uuid4())
        supervisor = SupervisorAgent(
            role=request.role or self.default_role,
            llm=None,
            limits=self.limits,
        )

        # 阶段 9：Supervisor 的 Trace 要接上并落库。
        #
        # 原先 `supervisor.trace` 恒为 None —— 路由决策、计划修订、
        # 步骤状态**全部没有进 `agent_trace` 表**，
        # 阶段 9.1/9.2 要求的"写入 Trace"根本无从谈起。
        supervisor.trace = AgentTrace(
            task_id=run_id,
            conversation_id=request.conversation_id,
            user_id=request.user_id,
            agent_name=supervisor.name,
            root_task_id=run_id,
        )

        # 任务先建后跑 —— 与 Single 模式一致。
        # （之前放在 finally 里，导致任务记录只有结束没有开始，
        #   /ai/manus/tasks 查不到进行中的任务。）
        AgentTaskStore.create(
            run_id,
            conversation_id=request.conversation_id,
            user_id=request.user_id,
            agent_name=supervisor.name,
            status="RUNNING",
        )

        with execution_context(
            task_id=run_id,
            user_id=request.user_id,
            conversation_id=request.conversation_id,
            root_task_id=run_id,
            agent_name=supervisor.name,
        ):
            status = "FINISHED"
            try:
                async for event in supervisor.run(
                    request.message,
                    root_task_id=run_id,
                ):
                    yield event
            except Exception as exc:  # pragma: no cover - 兜底
                logger.exception("multi mode run failed run_id=%s", run_id)
                message = f"任务未能完成：{friendly_user_message(exc)}"
                yield {"type": "text", "content": message}
                yield {"type": "done", "status": "FAILED"}
                status = "FAILED"
            finally:
                AgentTaskStore.update(
                    run_id,
                    status=status,
                    result_summary=(supervisor.execution.answer or "")[:500] or None,
                )
                # 阶段 9：Multi 模式的 Trace 也要落库
                self._persist_supervisor_trace(supervisor, status)
                # 阶段 9：Multi 模式也要落**运行态** ——
                # 计划在等确认时，续跑需要这份快照。
                self._persist_supervisor_state(
                    supervisor,
                    run_id,
                    request.conversation_id,
                    request.user_id,
                )
                self._save_history_text(
                    request.conversation_id,
                    request.message,
                    supervisor.execution.answer,
                )

    @staticmethod
    def _persist_supervisor_trace(supervisor, status: str) -> None:
        """把 Supervisor 的 Trace 落库（best-effort）。"""
        trace = getattr(supervisor, "trace", None)
        if trace is None:
            return
        try:
            trace.status = status
            AgentTraceStore.save(trace, None)
        except Exception:  # pragma: no cover
            logger.exception(
                "persist supervisor trace failed task_id=%s", trace.task_id
            )

    @staticmethod
    def _persist_supervisor_state(
        supervisor,
        run_id: str,
        conversation_id: str | None,
        user_id: str | None,
    ) -> None:
        """把 Supervisor 的运行态（含计划快照）存下来，供**续跑**用。

        阶段 9.2/9.3：计划在等确认时暂停，续跑要从这个状态恢复 ——
        所以必须把 `PlanState` 一起存下来。
        """
        try:
            plan = getattr(supervisor, "plan", None)
            run_state_store.save(
                AgentRunState(
                    run_id=run_id,
                    chat_id=conversation_id,
                    user_id=user_id,
                    task_id=run_id,
                    state=AgentState.IDLE,
                    execution={"status": supervisor.execution.status},
                    trace={"plan": plan.to_dict() if plan is not None else None},
                )
            )
        except Exception:  # pragma: no cover
            logger.exception("persist supervisor state failed run_id=%s", run_id)

    @staticmethod
    def _save_history_text(
        conversation_id: str | None, user_message: str, final_answer: str
    ) -> bool:
        """把本轮问答写回历史对话表（Multi 模式用）。

        Single 模式走 `_save_history(agent, ...)`（从 agent 上取状态）；
        Multi 模式没有单一 agent，所以直接用文本。
        """
        if not conversation_id:
            return False
        user_message = (user_message or "").strip()
        final_answer = (final_answer or "").strip()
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
