"""SupervisorAgent：Multi-Agent 模式的调度者（阶段 6）。

职责
----
Supervisor **不直接回答业务问题**，只做三件事：

1. **路由** —— 一次模型调用产出**结构化**的路由决策（目标 Agent / 任务说明 /
   依赖 / 是否需要追问）；模型不可用时用规则兜底。
2. **调度** —— 按依赖关系执行计划：无依赖的步骤**并行**，有依赖的**顺序**执行。
3. **整合** —— 把各子结果汇成最终回复；整合调用失败时降级为直接拼接摘要。

三种调度形态
------------
| 计划 | 行为 |
|---|---|
| 空计划 | 直接回复，不调度任何 Agent |
| 单步 | 直接调度 |
| 多步无依赖 | 并行执行 |
| 多步有依赖 | 顺序执行（拓扑分层，同层并行） |

**并行只对无依赖的步骤有意义** —— 有依赖的步骤必须等前一步的结果，
并行执行等于让后一步在缺输入的情况下跑，结果一定是错的。
所以实现是"拓扑分层 + 层内并行"，而不是简单的"全部并行"。

规则兜底路由
------------
模型不可用（欠费/超时/网络）时，Supervisor 仍然要能工作。
兜底顺序：

1. `AgentRegistry.route_by_rules()` —— 规则命中（平票时返回 None，
   **宁可交给上层也不硬选**：派错 Agent 比不派更糟）；
2. 规则也没命中 —— 回退到**通用客服 Agent**（直接回答，不调度）。

追问与计划修订的上限
--------------------
- 每个子 Agent 最多 **2 轮**追加调用（信息不全时才追问）；
- Supervisor 的计划修订总次数上限 **5 次**，超过转人工并在 Trace 记原因。

为什么要设上限
--------------
没有上限时，模型可能陷入"改计划 → 重新执行 → 再改计划"的循环，
既烧 token 又永远不收敛。上限是**熔断**，不是性能优化。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, AsyncIterator

from app.agent.context import execution_context, event_emitter
from app.agent.harness import AgentHarness, HarnessLimits
from app.agent.trace import StepKind, StepStatus, summarize_text
from app.agents.result import (
    AgentResult,
    AgentStatus,
    PlanState,
    PlanStatus,
    PlanStep,
    PlanStepStatus,
)
from app.agents.routing import (
    MODE_CLARIFY,
    MODE_DIRECT,
    MODE_MULTI,
    RoutingDecision,
    RoutingStep,
    parse_routing_decision,
)
from app.agents.spec import AgentRegistry, AgentSpec, get_agent_registry
from app.schema import Message

logger = logging.getLogger(__name__)

# 追问轮数上限：每个子 Agent 最多 2 轮追加调用
MAX_SUB_AGENT_TURNS = 2
# 计划修订次数上限：超过转人工
MAX_PLAN_REVISIONS = 5


def _accepts_two_args(callback: Any) -> bool:
    """判断回调是不是 `(event_type, payload)` 两参形式。

    用签名检查而不是"试调用"——
    单参回调收到两个参数会抛 `TypeError`，
    两参回调收到一个参数**也**会抛 `TypeError`，
    两种失败无法用异常区分，只能看签名。
    """
    import inspect

    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        return False

    positional = 0
    for parameter in signature.parameters.values():
        if parameter.kind in (
            parameter.POSITIONAL_ONLY,
            parameter.POSITIONAL_OR_KEYWORD,
        ):
            positional += 1
        elif parameter.kind == parameter.VAR_POSITIONAL:
            return True
    return positional >= 2


class SupervisorAgent:
    """Multi-Agent 调度者。

    参数
        registry:        业务 Agent 注册表
        role:            会话角色（透传给子 Agent）
        llm:             模型客户端（None = 用默认）
        limits:          子 Agent 的执行上限
        max_sub_turns:   子 Agent 追加追问轮数上限
        max_revisions:   计划修订次数上限
    """

    name: str = "SupervisorAgent"

    def __init__(
        self,
        *,
        registry: AgentRegistry | None = None,
        role: str = "customer",
        llm: Any | None = None,
        limits: HarnessLimits | None = None,
        max_sub_turns: int = MAX_SUB_AGENT_TURNS,
        max_revisions: int = MAX_PLAN_REVISIONS,
    ) -> None:
        self.registry = registry or get_agent_registry()
        self.role = role
        self._llm = llm
        self.limits = limits or HarnessLimits(
            max_steps=6, max_tool_calls=12, tool_timeout=30.0, total_timeout=90.0
        )
        self.max_sub_turns = max_sub_turns
        self.max_revisions = max_revisions

        # 本次执行的状态
        self.execution = _SupervisorExecution()
        self.plan: PlanState = PlanState()
        self.trace = None  # 由 Runner 注入（复用 BaseAgent 的 Trace 结构）
        self._llm_calls = 0
        # 计划修订次数（阶段 6.5：超过上限转人工）
        self.revision_count = 0
        # 追问轮数（阶段 6.5：每个子 Agent 最多 2 轮追加调用）
        self.sub_turns: dict[str, int] = {}
        # 写操作确认的登记（阶段 7 的 ConfirmationService 会消费）
        #
        # 这里记的是**本次执行中出现的待确认动作**，用于：
        # 1. 观测 —— 阶段 9 的 Trace 落库要能追溯"这次会话有哪些待确认操作"；
        # 2. 兜底 —— 计划结束时如果还有没解决的确认，明确告知用户。
        #
        # 凭据的**权威存储**是 `ConfirmationService`（全局），这里只是一份
        # 便于观测的镜像 —— 不能拿它当数据源用。
        self.pending_confirmations: list[dict[str, Any]] = []

    # -- 模型 ---------------------------------------------------------------
    def _resolve_llm(self) -> Any:
        if self._llm is not None:
            return self._llm
        from app import config
        from app.llm import LLM

        return LLM(model=config.LLM_MODEL_NAME)

    # ======================================================================
    # 6.1 路由
    # ======================================================================
    def route(self, user_input: str) -> RoutingDecision:
        """产出路由决策。

        优先走模型（结构化 JSON 输出）；模型不可用或输出不可解析时
        **降级到规则路由**。
        """
        catalog = self._agent_catalog()
        prompt = self._route_prompt(user_input, catalog)

        decision: RoutingDecision | None = None
        try:
            llm = self._resolve_llm()
            resp = llm.ask_tool(messages=[Message.user_message(prompt)])
            content = getattr(resp, "content", "") or ""
            if isinstance(resp, dict):
                content = str(resp.get("content", "") or "")
            self._llm_calls += 1
            decision = parse_routing_decision(content)
            if decision is None:
                logger.warning(
                    "supervisor route output unparsable, falling back to rules input=%r",
                    content[:120],
                )
        except Exception as exc:
            logger.warning("supervisor route failed, falling back to rules: %s", exc)
            decision = None

        if decision is not None:
            self._record_plan(decision, channel="llm")
            return decision

        # --- 规则兜底 ---
        fallback = self._route_by_rules(user_input, catalog)
        self._record_plan(fallback, channel="rule")
        return fallback

    def _route_by_rules(self, user_input: str, catalog: list[AgentSpec]) -> RoutingDecision:
        """规则兜底路由。

        1. `AgentRegistry.route_by_rules()` —— 关键词/正则命中。
           **平票返回 None**（不硬选）。
        2. 都没命中 —— 通用客服 Agent 直接回答。
        """
        spec = self.registry.route_by_rules(user_input)
        if spec is not None:
            return RoutingDecision(
                mode=MODE_MULTI,
                steps=[RoutingStep(agent=spec.name, task=user_input, depends_on=[], step_id="s1")],
                channel="rule",
                reason=f"规则命中业务域 {', '.join(spec.domains) or '未标注'}",
            )

        # 规则也没命中：交给通用客服 Agent（它有知识库与全部工具）
        general = self._general_agent()
        if general is not None:
            return RoutingDecision(
                mode=MODE_MULTI,
                steps=[RoutingStep(agent=general.name, task=user_input, depends_on=[], step_id="s1")],
                channel="rule",
                reason="规则未命中，回退到通用客服 Agent",
            )

        # 连通用 Agent 都没有 -> 直接回答（后面会由整合阶段兜底）
        return RoutingDecision(
            mode=MODE_DIRECT,
            direct_answer="",
            channel="rule",
            reason="没有可用业务 Agent",
        )

    def _general_agent(self) -> AgentSpec | None:
        """通用客服 Agent 规格（不按业务域划分的那个）。"""
        for spec in self.registry.all():
            if spec.enabled and not spec.domains:
                return spec
        return None

    def _agent_catalog(self) -> list[AgentSpec]:
        """可用业务 Agent 清单（给模型看的）。"""
        return [s for s in self.registry.all() if s.enabled]

    def _route_prompt(self, user_input: str, catalog: list[AgentSpec]) -> str:
        """组装路由提示词（替换模板占位符）。"""
        from app.prompts_registry import PROMPT_SUPERVISOR_ROUTE, get_prompt_registry

        template = get_prompt_registry().content(PROMPT_SUPERVISOR_ROUTE)
        if not template:
            template = "请把用户问题拆成任务并指派给合适的业务 Agent，只输出 JSON。"

        lines = []
        for spec in catalog:
            lines.append(
                f"- {spec.name}：{spec.description}"
                + (f"（数据域 {spec.data_scope}，风险 {spec.risk}）" if spec.data_scope else "")
            )
        agent_catalog = "\n".join(lines) if lines else "（暂无可用业务 Agent）"

        return template.replace("{agent_catalog}", agent_catalog).replace(
            "{user_input}", user_input
        )

    def _record_plan(self, decision: RoutingDecision, *, channel: str) -> None:
        """把路由决策记进 Trace（阶段 5.5 的业务事件类型）。"""
        decision.channel = channel
        if self.trace is None:
            return
        self.trace.record(
            StepKind.PLAN_UPDATED,
            status=StepStatus.OK,
            plan_version=self.plan.version,
            plan_step_type=decision.mode,
            extra={
                "mode": decision.mode,
                "channel": channel,
                "reason": decision.reason,
                "steps": [s.to_dict() for s in decision.steps],
                "need_clarify": decision.need_clarify,
                "clarify_question": decision.clarify_question,
            },
        )

    # ======================================================================
    # 6.1c 计划执行
    # ======================================================================
    def _build_plan(self, decision: RoutingDecision) -> PlanState:
        """把路由决策转成 `PlanState`。"""
        state = PlanState(root_task_id=self.execution.root_task_id or "")
        # 先生成 step_id —— 依赖关系要用**同一个** step_id 集合，
        # 不能一边用生成值、一边用模型给的原始值（可能是空串）。
        step_ids: list[str] = [
            step.step_id or f"s{index + 1}"
            for index, step in enumerate(decision.steps)
        ]
        for index, step in enumerate(decision.steps):
            plan_step = PlanStep(
                step_id=step_ids[index],
                agent_name=step.agent,
                task=step.task,
                depends_on=[],
            )
            # 模型给的是**步骤序号**（从 1 开始），转成 step_id
            plan_step.depends_on = [
                step_ids[d - 1]
                for d in step.depends_on
                if 0 < d <= len(step_ids)
            ]
            state.add_step(plan_step)
        self.plan = state
        return state

    def _layers(self, state: PlanState) -> list[list[PlanStep]]:
        """按依赖关系分层：同层无依赖（可并行），层间有依赖（顺序）。"""
        layers: list[list[PlanStep]] = []
        placed: set[str] = set()
        remaining = list(state.steps)

        while remaining:
            # 本层 = 依赖都已就位的步骤
            layer = [
                s for s in remaining
                if all(dep in placed for dep in s.depends_on)
            ]
            if not layer:
                # 有环 —— 剩下的步骤依赖彼此，只能顺序执行
                layer = [remaining[0]]
            layers.append(layer)
            for s in layer:
                placed.add(s.step_id)
            remaining = [s for s in remaining if s.step_id not in placed]

        return layers

    async def execute_plan(
        self,
        decision: RoutingDecision,
        *,
        on_event: Any = None,
    ) -> list[AgentResult]:
        """执行计划，返回各步骤的结果。

        `on_event` 是可选回调（用于把进度事件抛给 SSE 层）。

        阶段 9 的三项行为都落在这里
        --------------------------
        1. **依赖失败 -> 下游跳过**（9.1）：每层执行前先把依赖失败的
           待执行步骤标成 `SKIPPED`，它们**不执行**、不进结果。
        2. **执行中调整目标 Agent**（9.2）：`_reassign_targets` 可以在
           层与层之间把后续步骤改派给别的 Agent。
        3. **遇确认暂停整个计划**（9.3）：某层出现 `WAITING` 时，
           **不再执行后续层**，计划状态置 `WAITING`，把控制权交回用户。
        """
        state = self._build_plan(decision)
        results: list[AgentResult] = []

        for layer in self._layers(state):
            # --- 阶段 9.2：先看能不能把后续步骤改派出去 ---
            #
            # 顺序很关键：**改派必须在跳过之前**。
            # 改派的语义是"这个活换一家干，换的那家能独立完成"，
            # 所以改派后这一步不再依赖失败的前置。
            # 如果先跳过，改派后的步骤已经变成 SKIPPED，改派就白做了。
            self._reassign_targets(state, results)

            # --- 阶段 9.1：依赖失败的步骤标为跳过，不执行 ---
            skipped = state.skip_blocked_steps()
            for step in skipped:
                await self._emit(
                    on_event,
                    "agent",
                    {
                        "stepId": step.step_id,
                        "agent": step.agent_name,
                        "status": str(PlanStepStatus.SKIPPED),
                        "summary": step.error or "依赖的前置步骤失败，已跳过",
                        "error": step.error,
                    },
                )
                self._record_step_event(step, PlanStepStatus.SKIPPED, step.error or "")

            # 本层里被跳过的步骤不执行
            runnable = [s for s in layer if s.status == PlanStepStatus.PENDING]
            if not runnable:
                continue

            if len(runnable) == 1:
                # 单步：直接执行（不额外起线程，直接 await）
                result = await self._execute_step(runnable[0])
                results.append(result)
                await self._emit(
                    on_event,
                    "agent",
                    self._agent_event(runnable[0], result),
                )
            else:
                # 同层无依赖 -> 并行
                parallel_results = await asyncio.gather(
                    *[self._execute_step(s) for s in runnable],
                    return_exceptions=True,
                )
                for step, item in zip(runnable, parallel_results):
                    if isinstance(item, BaseException):
                        result = AgentResult(
                            agent_name=step.agent_name,
                            status=AgentStatus.FAILED,
                            error_code="AGENT_INTERNAL",
                            error_message=str(item),
                        )
                    else:
                        result = item
                    results.append(result)
                    await self._emit(
                        on_event,
                        "agent",
                        self._agent_event(step, result),
                    )

            # --- 阶段 9.3：有步骤在等确认 -> 暂停整个计划 ---
            #
            # 不暂停的话，后续层会**在用户还没确认的情况下**继续跑 ——
            # 比如"改地址"要确认，"查新地址的运费"就不该先跑。
            waiting = state.waiting_steps()
            if waiting:
                state.refresh_status()
                self._record_plan_pause(state, waiting)
                await self._emit(
                    on_event,
                    "plan",
                    {
                        "mode": decision.mode,
                        "channel": "paused",
                        "reason": "有子任务需要确认，已暂停整个计划",
                        "planVersion": state.version,
                        "planStatus": state.status,
                        "waitingSteps": [
                            {"stepId": s.step_id, "agent": s.agent_name, "task": s.task}
                            for s in waiting
                        ],
                        "steps": [s.to_dict() for s in state.steps],
                    },
                )
                break

        state.refresh_status()
        return results

    def _record_step_event(
        self, step: PlanStep, status: PlanStepStatus, detail: str = ""
    ) -> None:
        """把步骤状态变化记进 Trace（阶段 9）。"""
        if self.trace is None:
            return
        self.trace.record(
            StepKind.AGENT_RESULT,
            status=(
                StepStatus.OK
                if status in (PlanStepStatus.DONE, PlanStepStatus.SKIPPED)
                else StepStatus.FAILED
            ),
            plan_step_id=step.step_id,
            plan_step_type=str(status),
            plan_version=self.plan.version,
            extra={
                "agent": step.agent_name,
                "task": step.task,
                "stepStatus": str(status),
                "detail": detail,
                "revision": step.revision,
            },
        )

    def _record_plan_pause(self, state: PlanState, waiting: list[PlanStep]) -> None:
        """把"计划因等待确认而暂停"记进 Trace。

        没有这条记录，事后无法区分：
        - "计划跑完了，只是有一项在等确认"
        - "计划被暂停了，后续层根本没跑"

        这两者在监控上是完全不同的故障形态。
        """
        if self.trace is None:
            return
        self.trace.record(
            StepKind.PLAN_UPDATED,
            status=StepStatus.OK,
            plan_version=state.version,
            plan_step_type="paused",
            extra={
                "reason": "有子任务需要确认，暂停整个计划",
                "planStatus": state.status,
                "waitingSteps": [
                    {"stepId": s.step_id, "agent": s.agent_name, "task": s.task}
                    for s in waiting
                ],
            },
        )

    def _reassign_targets(
        self, state: PlanState, results: list[AgentResult]
    ) -> None:
        """执行中调整**后续步骤**的目标 Agent（阶段 9.2）。

        触发条件：前面某个子 Agent 失败了，而它后面的步骤本该由
        **另一个** Agent 来做（换一家更擅长）。

        调整规则（刻意保守）
        ------------------
        - 只改**还没开始**的步骤（`PENDING`）；
        - 只改**依赖失败步骤**的那些后续步骤 ——
          它们本来就要被跳过了，改派才有意义（改成能干活的 Agent）；
        - 改派目标必须**已注册**，否则派过去必然失败。

        每次改派都会 bump 计划版本号 —— 这样"这个计划被改过几次"
        在 Trace 里查得到。
        """
        failed_agents = {
            r.agent_name for r in results if not r.success and r.agent_name
        }
        if not failed_agents:
            return

        # 失败的步骤 ID（用于判断"谁依赖了失败的前置"）
        failed_step_ids = {
            st.step_id
            for st in state.steps
            if st.status == PlanStepStatus.FAILED
            and st.agent_name in failed_agents
        }
        if not failed_step_ids:
            return

        candidates = [
            s for s in state.steps
            if s.status == PlanStepStatus.PENDING
            and any(dep in failed_step_ids for dep in s.depends_on)
        ]
        if not candidates:
            return

        reassigned: list[dict[str, Any]] = []
        for step in candidates:
            replacement = self._find_replacement_agent(step, failed_agents)
            if replacement is None:
                continue
            before = step.agent_name
            if state.reassign_step(step.step_id, replacement, reason="前置步骤失败，改派"):
                state.revise()
                reassigned.append(
                    {
                        "stepId": step.step_id,
                        "from": before,
                        "to": replacement,
                    }
                )
                self._record_reassignment(step, before, replacement)

        if reassigned and self.trace is not None:
            self.trace.record(
                StepKind.PLAN_UPDATED,
                status=StepStatus.OK,
                plan_version=state.version,
                plan_step_type="reassign",
                extra={
                    "reason": "前置步骤失败，改派后续步骤的目标 Agent",
                    "reassigned": reassigned,
                },
            )

    def _find_replacement_agent(
        self, step: PlanStep, failed_agents: set[str]
    ) -> str | None:
        """找一个能接替失败 Agent 的业务 Agent。

        判定方式：**按任务文本**重新选派，而不是按 domain 交集。

        为什么不用 domain 交集
        ------------------
        三个专家 Agent 的 domain 是**互斥**的
        （order / customer / product），domain 交集永远为空 ——
        这条规则实际上一条都匹配不上，等于没有改派能力。

        为什么不用"通用兜底 Agent"顶替
        --------------------------
        兜底 Agent 有全部工具，什么都能干。用它顶替会让多 Agent
        **退化成单 Agent** —— 那还不如一开始就用 Single 模式。

        所以这里用**规则路由**给这个任务重新选一个专家：
        选出来的必须是**带 domain 的专家**（排除兜底），
        且不能是刚失败的那个。
        """
        current = step.agent_name

        # 按任务文本重新路由 —— 拿到的是"最适合这个任务的专家"
        replacement = self.registry.route_by_rules(step.task or "")
        if replacement is None or replacement.name == current:
            return None
        if replacement.name in failed_agents:
            return None
        # 兜底 Agent（无 domain）不做接替
        if not replacement.domains:
            return None
        return replacement.name

    def _record_reassignment(
        self, step: PlanStep, before: str, after: str
    ) -> None:
        """把一次目标 Agent 改派记进 Trace（阶段 9.2）。

        任务书要求「每次计划调整写入轨迹」——
        没有这条记录，事后无法回答"这个步骤当初为什么换人了"。
        """
        if self.trace is None:
            return
        self.trace.record(
            StepKind.PLAN_UPDATED,
            status=StepStatus.OK,
            plan_version=self.plan.version,
            plan_step_type="reassign",
            extra={
                "stepId": step.step_id,
                "from": before,
                "to": after,
                "reason": "前置步骤失败，改派后续步骤的目标 Agent",
            },
        )

    # ======================================================================
    # 阶段 9.2：WAITING 续跑
    # ======================================================================
    async def resume(
        self,
        user_input: str,
        *,
        root_task_id: str | None = None,
        plan_state: PlanState | None = None,
        on_event: Any = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """从 `WAITING` 状态**续跑**计划（阶段 9.2）。

        场景
        ----
        阶段 9.3 里，一个子任务在等用户确认写操作，整个计划被暂停。
        用户点确认（或补充了信息）之后，要**从暂停处继续**，
        而不是重跑整个计划。

        续跑规则
        --------
        1. **已完成的步骤不重跑** —— 重跑既浪费 token，
           又可能得到不同结果，让最终回复自相矛盾；
        2. `WAITING` 的步骤**重新执行**（带确认凭据）；
        3. 被跳过的步骤（`SKIPPED`）保持跳过 ——
           它们的前置已经失败了，重跑没有意义；
        4. 计划版本号 +1 —— 续跑是一次新的计划版本。

        参数
        ----
            plan_state: 上次暂停时的计划快照。
                       传入则续跑该计划；不传则按 `user_input` 重新规划
                       （此时是"重新开始"而不是"续跑"）。
        """
        self.execution.root_task_id = root_task_id or self.execution.root_task_id
        started = time.perf_counter()

        queue: asyncio.Queue = asyncio.Queue()

        async def _push(event: dict[str, Any]) -> None:
            await queue.put(event)
            if on_event is not None:
                await self._emit(on_event, event["type"], event.get("data", {}))

        def _drain() -> list[dict[str, Any]]:
            events: list[dict[str, Any]] = []
            while not queue.empty():
                events.append(queue.get_nowait())
            return events

        def _child_event_emitter(event_type: str, payload: dict[str, Any]) -> None:
            if event_type == "confirm":
                self.pending_confirmations.append({
                    "token": payload.get("token"),
                    "action": payload.get("action"),
                    "target": payload.get("target"),
                    "paramsSummary": payload.get("paramsSummary"),
                    "agent": payload.get("agent"),
                })
            queue.put_nowait({"type": event_type, "data": payload})

        with event_emitter(_child_event_emitter):
            if plan_state is None:
                # 没有快照 -> 当作一次全新的执行
                async for event in self.run(
                    user_input, root_task_id=root_task_id, on_event=on_event
                ):
                    yield event
                return

            # 恢复计划：版本号 +1（续跑是新版本）
            state = plan_state
            state.revise()
            self.plan = state

            # 把 WAITING 的步骤放回 PENDING —— 它们要重跑
            resumed = [s for s in state.steps if s.status == PlanStepStatus.WAITING]
            for step in resumed:
                step.status = PlanStepStatus.PENDING
                step.result = None
                step.error = None
                step.started_at = None
                step.ended_at = None

            await _push({
                "type": "plan",
                "data": {
                    "mode": MODE_MULTI,
                    "channel": "resume",
                    "reason": f"从等待状态续跑，重试 {len(resumed)} 个步骤",
                    "planVersion": state.version,
                    "planStatus": state.status,
                    "steps": [s.to_dict() for s in state.steps],
                },
            })
            for event in _drain():
                yield event

            # 只跑还没做完的步骤
            pending_steps = [
                s for s in state.steps if s.status == PlanStepStatus.PENDING
            ]
            results = await self._execute_pending_steps(
                state, pending_steps, on_event=_push
            )
            for event in _drain():
                yield event

            # 把已完成步骤的历史结果也纳入整合
            all_results = [
                s.result for s in state.steps
                if s.result is not None and s.status == PlanStepStatus.DONE
            ]
            all_results.extend(results)

            state.refresh_status()
            answer = self.synthesize(user_input, all_results)
            self.execution.elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
            self.execution.answer = answer
            self.execution.status = (
                "WAITING" if state.is_waiting
                else ("SUCCESS" if all(r.success for r in all_results) else "PARTIAL")
            )

            yield {"type": "text", "content": answer}
            yield {"type": "done", "status": "FINISHED"}

    async def _execute_pending_steps(
        self,
        state: PlanState,
        pending_steps: list[PlanStep],
        on_event: Any = None,
    ) -> list[AgentResult]:
        """续跑：执行指定的待执行步骤（保持依赖顺序）。"""
        results: list[AgentResult] = []
        remaining = list(pending_steps)
        placed: set[str] = set()

        while remaining:
            layer = [
                s for s in remaining
                if all(
                    dep in placed
                    or any(
                        d.step_id in placed and d.status == PlanStepStatus.DONE
                        for d in state.steps
                    )
                    for dep in s.depends_on
                )
            ]
            if not layer:
                layer = [remaining[0]]

            for step in layer:
                if step.status != PlanStepStatus.PENDING:
                    continue
                result = await self._execute_step(step)
                results.append(result)
                await self._emit(
                    on_event, "agent", self._agent_event(step, result)
                )

            # 依赖失败的步骤跳过
            state.skip_blocked_steps()
            for step in layer:
                placed.add(step.step_id)
            remaining = [s for s in remaining if s.step_id not in placed]

        return results

    async def _execute_step(self, step: PlanStep) -> AgentResult:
        """执行一个计划步骤：记 Trace + 派发给对应业务 Agent。

        分成两层：
        - `_execute_step` —— 记 Trace（派发/结果），再调 `_run_step`；
        - `_run_step` —— 真正执行（测试可以替换它来脚本化结果）。

        分开是为了**可测**：阶段 9 的行为验证需要控制
        "这一步成功/失败/等待"，但 Trace 记录**必须**照常发生。
        """
        # 阶段 9：派发也记进 Trace —— 只有结果没有派发，
        # 事后无法回答"这个步骤是派给谁的、派了没有"。
        if self.trace is not None:
            self.trace.record(
                StepKind.AGENT_DISPATCH,
                status=StepStatus.OK,
                plan_step_id=step.step_id,
                plan_step_type="dispatch",
                plan_version=self.plan.version,
                extra={
                    "agent": step.agent_name,
                    "task": step.task,
                    "dependsOn": list(step.depends_on),
                    "revision": step.revision,
                },
            )

        result = await self._run_step(step)

        self._record_step_event(
            step,
            step.status,
            result.error_message or result.error_code or "",
        )
        return result

    async def _run_step(self, step: PlanStep) -> AgentResult:
        """真正执行一个计划步骤（派发给对应业务 Agent）。"""
        spec = self.registry.get(step.agent_name)
        if spec is None:
            return AgentResult(
                agent_name=step.agent_name,
                status=AgentStatus.FAILED,
                error_code="AGENT_NOT_FOUND",
                error_message=f"未注册的业务 Agent：{step.agent_name}",
            )

        from app.agents.agent_as_tool import AgentAsTool

        step.status = PlanStepStatus.RUNNING
        step.started_at = time.time()

        tool = AgentAsTool(
            spec,
            parent_agent=None,   # Supervisor 不是 BaseAgent，用不到父级 Trace
            role=self.role,
            llm=self._llm,
            tool_timeout=self.limits.total_timeout,
            max_steps=self.limits.max_steps,
        )
        result = await tool.run_agent(step.task)

        step.result = result
        step.ended_at = time.time()
        # 阶段 7：子 Agent 返回 WAITING（等待用户确认写操作）时，
        # 步骤状态必须是 WAITING 而不是 FAILED。
        #
        # 标成 FAILED 会引发两个错误：
        # 1. `plan.any_failed()` 为真 -> Supervisor 以为失败，触发"计划修订"，
        #    重新跑一遍这个步骤 —— 而写操作的凭据是一次性的，重跑必然失败；
        # 2. 最终整合会把"等待确认"说成"任务失败"，用户看到的是错误信息
        #    而不是"请确认这次操作"。
        if result.status == AgentStatus.WAITING:
            step.status = PlanStepStatus.WAITING
        else:
            step.status = (
                PlanStepStatus.DONE if result.success else PlanStepStatus.FAILED
            )
        if not result.success and step.status == PlanStepStatus.FAILED:
            step.error = result.error_message or result.error_code
        return result

    # ======================================================================
    # 6.5 计划修订与追问上限
    # ======================================================================
    def can_revise(self) -> bool:
        """是否还能修订计划。"""
        return self.revision_count < self.max_revisions

    def revise(self, decision: RoutingDecision) -> bool:
        """修订计划。超过上限返回 False（调用方应转人工）。

        阶段 9.1：修订会 **bump 计划版本号**（`PlanState.revise()`）。
        原先版本号恒为 1 —— 修订了几次都区分不出来，
        Trace 里的 `plan_version` 也就失去了意义。
        """
        if not self.can_revise():
            logger.warning(
                "plan revision limit reached limit=%s, will handoff to human",
                self.max_revisions,
            )
            self._record_revision_limit()
            return False
        self.revision_count += 1
        # 版本号 +1 —— 必须**先** bump 再记录，否则写进 Trace 的
        # 还是旧版本号。
        self.plan.revise()
        self._record_plan(decision, channel="revision")
        return True

    def _record_revision_limit(self) -> None:
        """把"修订超限"记进 Trace。

        任务书 6.5：「超过上限转人工并在 Trace 中记录原因」。
        没有这条记录，事后无法区分"任务正常完成"与
        "卡在修订循环里被迫转人工" —— 两者在监控上完全不同。
        """
        if self.trace is None:
            return
        self.trace.record(
            StepKind.PLAN_UPDATED,
            status=StepStatus.FAILED,
            plan_version=self.plan.version,
            plan_step_type="revision_limit",
            extra={
                "reason": f"计划修订次数已达上限（{self.max_revisions} 次），转人工",
                "revision_count": self.revision_count,
                "max_revisions": self.max_revisions,
            },
        )

    def can_ask_followup(self, agent_name: str) -> bool:
        """某个子 Agent 是否还能追加追问。"""
        used = self.sub_turns.get(agent_name, 0)
        return used < self.max_sub_turns

    def record_followup(self, agent_name: str) -> None:
        """记一次追加追问。"""
        self.sub_turns[agent_name] = self.sub_turns.get(agent_name, 0) + 1

    def _revision_limit_result(self) -> AgentResult:
        """计划修订超限时的结果 —— 明确说明要转人工。"""
        return AgentResult(
            agent_name="SupervisorAgent",
            status=AgentStatus.FAILED,
            error_code="PLAN_REVISION_LIMIT",
            error_message=(
                f"计划修订次数已达上限（{self.max_revisions} 次），"
                "需要人工介入处理。"
            ),
        )

    @staticmethod
    def _agent_event(step: PlanStep, result: AgentResult) -> dict[str, Any]:
        """构造 SSE 的 `agent` 事件负载。"""
        return {
            "stepId": step.step_id,
            "agent": result.agent_name or step.agent_name,
            "status": str(result.status),
            "summary": result.summary or result.answer[:200],
            "error": result.error_message,
        }

    @staticmethod
    async def _emit(on_event: Any, event_type: str, payload: dict[str, Any]) -> None:
        """调用事件回调（失败不影响主流程）。

        回调签名有两种，**都支持**：

        1. `on_event(event)` —— 收整个事件字典 `{"type", "data"}`；
        2. `on_event(event_type, payload)` —— 收拆开的类型与负载。

        为什么要支持两种
        ----------------
        `run()` 内部用的是 `_push(event)`（单参数字典），
        而 `execute_plan(on_event=...)` 的调用方（测试、Runner）
        习惯用 `(event_type, payload)` 两参形式。

        先按两参调用、失败再回退单参 —— 但**不能靠异常判断**，
        因为单参回调收到两个参数会抛 `TypeError`，
        而两参回调收到一个参数也会抛 —— 两种失败无法区分。

        所以用**签名检查**（`inspect`）来判断，不靠试错。
        """
        if on_event is None:
            return
        try:
            event = {"type": event_type, "data": payload}
            if _accepts_two_args(on_event):
                result = on_event(event_type, payload)
            else:
                result = on_event(event)
            if asyncio.iscoroutine(result):
                await result
        except Exception:
            logger.exception("supervisor event emit failed type=%s", event_type)

    # ======================================================================
    # 6.1d 结果整合
    # ======================================================================
    def synthesize(self, user_input: str, results: list[AgentResult]) -> str:
        """把子结果整合成最终回复。

        **模型调用失败时降级为直接拼接各子结果摘要** ——
        拿不到整合回复也不能让用户看到空白。
        """
        if not results:
            return ""

        prompt = self._synthesize_prompt(user_input, results)
        try:
            llm = self._resolve_llm()
            resp = llm.ask_tool(messages=[Message.user_message(prompt)])
            content = getattr(resp, "content", "") or ""
            if isinstance(resp, dict):
                content = str(resp.get("content", "") or "")
            self._llm_calls += 1
            if content.strip():
                return content.strip()
            logger.warning("supervisor synthesize returned empty content")
        except Exception as exc:
            logger.warning("supervisor synthesize failed, fallback to concatenation: %s", exc)

        # --- 降级：直接拼接摘要 ---
        return self._concatenate(results)

    @staticmethod
    def _concatenate(results: list[AgentResult]) -> str:
        """降级整合：直接拼接各子结果摘要。

        失败的部分要**明确说明** —— 把"失败"说成"已完成"是客服场景
        最严重的错误。

        **等待确认（WAITING）不算失败** —— 阶段 7 的写操作确认会让子任务
        停在这里等用户点确认，说成"未能完成"会让用户以为出错了。
        """
        parts: list[str] = []
        for result in results:
            name = result.agent_name or "子任务"
            if result.success:
                text = result.summary or result.answer
                if text:
                    parts.append(f"【{name}】{text}")
            elif result.status == AgentStatus.WAITING:
                parts.append(
                    f"【{name}】该操作需要您确认后才能继续，请在上方确认或取消本次操作。"
                )
            else:
                reason = result.error_message or result.error_code or "未知原因"
                parts.append(f"【{name}】该部分未能完成：{reason}")
        return "\n".join(parts) if parts else "抱歉，暂时无法完成这个请求。"

    def _synthesize_prompt(self, user_input: str, results: list[AgentResult]) -> str:
        from app.prompts_registry import PROMPT_SUPERVISOR_SYNTHESIZE, get_prompt_registry

        template = get_prompt_registry().content(PROMPT_SUPERVISOR_SYNTHESIZE)
        if not template:
            template = "请把以下子任务结果整合成给用户的回复：\n{results}\n\n用户问题：{user_input}\n"

        lines = []
        for result in results:
            name = result.agent_name or "子任务"
            if result.success:
                content = result.summary or result.answer or "（无内容）"
                lines.append(f"[{name}] 成功：{content}")
            elif result.status == AgentStatus.WAITING:
                # 等待确认 —— 不是失败，别让模型把它说成失败
                lines.append(
                    f"[{name}] 等待用户确认：该操作尚未执行，"
                    "请告知用户需要确认后才会继续，不要说成失败。"
                )
            else:
                reason = result.error_message or result.error_code or "未知原因"
                lines.append(f"[{name}] 失败：{reason}")

        return template.replace("{results}", "\n".join(lines)).replace(
            "{user_input}", user_input
        )

    def _revise_plan(
        self, user_input: str, results: list[AgentResult]
    ) -> RoutingDecision | None:
        """计划修订：失败后重新规划一次。

        只重跑**失败或未完成**的步骤 —— 已经成功的步骤不必重做
        （重做既浪费 token，又可能得到不同的结果让最终回复自相矛盾）。

        修订次数用尽时返回 None（调用方转人工）。
        """
        if not self.can_revise():
            return None

        failed_agents = {
            r.agent_name for r in results if not r.success and r.agent_name
        }
        if not failed_agents:
            return None

        # 让模型基于失败原因重新规划（仍走结构化输出）
        prompt = self._revise_prompt(user_input, results)
        try:
            llm = self._resolve_llm()
            resp = llm.ask_tool(messages=[Message.user_message(prompt)])
            content = getattr(resp, "content", "") or ""
            if isinstance(resp, dict):
                content = str(resp.get("content", "") or "")
            self._llm_calls += 1
            decision = parse_routing_decision(content)
            if decision is None or not decision.steps:
                return None
        except Exception as exc:
            logger.warning("supervisor revise failed: %s", exc)
            return None

        # 只保留针对失败 Agent 的修订步骤
        revised_steps = [s for s in decision.steps if s.agent in failed_agents]
        if not revised_steps:
            logger.info("revision produced no steps for failed agents, keeping original")
            return None

        decision.steps = revised_steps
        decision.mode = MODE_MULTI
        decision.reason = f"修订计划：重跑失败的 {', '.join(failed_agents)}"
        if not self.revise(decision):
            return None
        return decision

    def _revise_prompt(self, user_input: str, results: list[AgentResult]) -> str:
        """组装修订计划的提示词。"""
        lines = []
        for result in results:
            name = result.agent_name or "子任务"
            if result.success:
                lines.append(f"[{name}] 成功")
            else:
                reason = result.error_message or result.error_code or "未知原因"
                lines.append(f"[{name}] 失败：{reason}")

        catalog = "\n".join(
            f"- {spec.name}: {spec.description}" for spec in self._agent_catalog()
        )
        return (
            "你是智能客服系统的调度者。上一次执行有子任务失败了，"
            "请针对失败部分重新规划，只输出失败的子任务。\n\n"
            "只输出一个 JSON 对象，不要解释：\n"
            '{"mode":"multi","steps":[{"agent":"<Agent名>","task":"<重试任务>","depends_on":[]}]}\n\n'
            f"可用业务 Agent：\n{catalog}\n\n"
            f"上次结果：\n{chr(10).join(lines)}\n\n"
            f"用户原始问题：\n{user_input}\n"
        )

    # ======================================================================
    # 6.3 工具集
    # ======================================================================
    def build_tools(self) -> list[Any]:
        """Supervisor 自己的工具集。

        任务书 6.3："Supervisor 自己的工具只有：各业务 Agent、`handoff`、
        `confirm_action`、`ask_human`、`terminate`。"

        注意：**不包含业务工具**（order_get、knowledge_base 等）——
        那些属于业务 Agent。Supervisor 直接看到业务工具会导致它绕过
        调度自己去查数据，多 Agent 就退化成了单 Agent。
        """
        from app.tools.AskHumanTool import AskHumanTool
        from app.tools.supervisor_tools import ConfirmActionTool, HandoffTool
        from app.tools.TerminateTool import TerminateTool

        return [
            HandoffTool(),
            ConfirmActionTool(),
            AskHumanTool(),
            TerminateTool(),
        ]

    # ======================================================================
    # 对外：执行一次完整的多 Agent 任务
    # ======================================================================
    async def run(
        self,
        user_input: str,
        *,
        root_task_id: str | None = None,
        on_event: Any = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """执行一次多 Agent 任务，产出事件流。

        事件
            {"type": "plan",   "data": {...}}   计划（新增）
            {"type": "agent",  "data": {...}}   子 Agent 完成（新增）
            {"type": "text",   "content": str}  最终回复
            {"type": "done",   "status": str}
        """
        self.execution.root_task_id = root_task_id or self.execution.root_task_id
        started = time.perf_counter()

        # 进度事件通过队列回传 —— 计划执行是"边跑边出事件"的，
        # 而执行函数本身不产出事件，只能用队列把两者接起来。
        queue: asyncio.Queue = asyncio.Queue()

        async def _push(event: dict[str, Any]) -> None:
            """事件回调（签名与 `SupervisorAgent._emit` 的约定一致）。"""
            await queue.put(event)
            if on_event is not None:
                await self._emit(on_event, event["type"], event.get("data", {}))

        def _drain() -> list[dict[str, Any]]:
            """把队列里积压的事件取出来（同步 —— 队列此时必然非空）。"""
            events: list[dict[str, Any]] = []
            while not queue.empty():
                events.append(queue.get_nowait())
            return events

        # 阶段 7：子 Agent 的 confirm 事件要能冒泡到 SSE。
        #
        # 链路：写工具 -> 子 Agent 的 pending_events -> AgentAsTool 转发 ->
        #       本层的 ContextVar 回调 -> 队列 -> SSE。
        #
        # 必须在 execute_plan **之前**装上 —— 子 Agent 是 execute_plan 里跑的。
        def _child_event_emitter(event_type: str, payload: dict[str, Any]) -> None:
            """子 Agent 冒泡上来的事件（同步回调 -> 塞进队列）。"""
            if event_type == "confirm":
                # 阶段 7：Supervisor **持有**待确认动作（任务书 7.3
                # 「Multi 模式下由 Supervisor 持有并传递凭据」）。
                # 凭据本身在 ConfirmationService 里，这里记一份镜像用于观测。
                self.pending_confirmations.append({
                    "token": payload.get("token"),
                    "action": payload.get("action"),
                    "target": payload.get("target"),
                    "paramsSummary": payload.get("paramsSummary"),
                    "agent": payload.get("agent"),
                })
            queue.put_nowait({"type": event_type, "data": payload})

        with event_emitter(_child_event_emitter):
            # ① 路由
            decision = self.route(user_input)
            await _push({
                "type": "plan",
                "data": {
                    "mode": decision.mode,
                    "channel": decision.channel,
                    "reason": decision.reason,
                    "steps": [s.to_dict() for s in decision.steps],
                    "needClarify": decision.need_clarify,
                    "clarifyQuestion": decision.clarify_question,
                },
            })
            for event in _drain():
                yield event

            # ② 空计划 -> 直接回复
            if decision.is_empty:
                if decision.need_clarify:
                    text = decision.clarify_question or "请补充一下具体需求。"
                    yield {"type": "text", "content": text}
                    yield {"type": "done", "status": "FINISHED"}
                    return
                text = decision.direct_answer or ""
                if not text:
                    # 连兜底回复都没有 -> 走通用客服 Agent
                    results = await self.execute_plan(
                        self._route_by_rules(user_input, self._agent_catalog()),
                        on_event=_push,
                    )
                    for event in _drain():
                        yield event
                    text = self.synthesize(user_input, results)
                yield {"type": "text", "content": text}
                yield {"type": "done", "status": "FINISHED"}
                return

            # ③ 执行计划
            results = await self.execute_plan(decision, on_event=_push)
            for event in _drain():
                yield event

            # ④ 计划里有步骤失败 -> 尝试修订一次计划（重跑未完成的步骤）
            #
            # 阶段 9.3：**计划在等确认时不能修订** ——
            # 写操作的凭据是一次性的，重跑必然失败；
            # 而且用户还没确认，重跑等于替用户做了决定。
            if self.plan.is_waiting:
                logger.info(
                    "plan paused waiting for confirmation, skipping revision "
                    "waiting_steps=%s",
                    [s.step_id for s in self.plan.waiting_steps()],
                )
            elif self.plan.any_failed() and self.can_revise():
                revised = self._revise_plan(user_input, results)
                if revised is not None:
                    await _push({
                        "type": "plan",
                        "data": {
                            "mode": revised.mode,
                            "channel": "revision",
                            "reason": revised.reason,
                            "steps": [s.to_dict() for s in revised.steps],
                            "revisionCount": self.revision_count,
                            "planVersion": self.plan.version,
                        },
                    })
                    for event in _drain():
                        yield event
                    results = await self.execute_plan(revised, on_event=_push)
                    for event in _drain():
                        yield event
            elif self.plan.any_failed() and not self.can_revise():
                # 修订次数已用尽 -> 明确转人工
                logger.warning("plan revision limit reached, handoff to human")
                results.append(self._revision_limit_result())

            # ⑤ 整合
            answer = self.synthesize(user_input, results)
            self.execution.elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
            self.execution.answer = answer
            # 阶段 9.3：计划级状态 —— 有步骤在等确认时，整个执行是
            # "WAITING" 而不是 "PARTIAL"/"SUCCESS"。
            # 说成"已完成"会让用户以为操作已经执行了。
            if self.plan.is_waiting:
                self.execution.status = "WAITING"
            elif all(r.success for r in results):
                self.execution.status = "SUCCESS"
            else:
                self.execution.status = "PARTIAL"

            yield {"type": "text", "content": answer}
            yield {"type": "done", "status": "FINISHED"}


class _SupervisorExecution:
    """Supervisor 自己的执行状态（轻量版，不复用 BaseAgent 的 pydantic 模型）。"""

    def __init__(self) -> None:
        self.root_task_id: str | None = None
        self.status: str = "RUNNING"
        self.answer: str = ""
        self.elapsed_ms: float = 0.0
        self.started_at: float = time.time()
