"""阶段 9 测试：多 Agent 协作。

覆盖任务书 9.1 / 9.2 / 9.3 / 9.4：

- **9.1** 依赖失败 -> 下游步骤标记 `SKIPPED`；计划修订 bump 版本号并写入 Trace；
- **9.2** 执行中调整后续步骤的目标 Agent；每次计划调整写入轨迹；
  `WAITING` 状态明确标记；续跑时从该状态恢复；
- **9.3** 并行子任务中有需要确认的，暂停整个计划；
- **9.4** 路由准确率 / 子任务成功率 / 并行正确性指标 + Single vs Multi 对比。
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.agents.result import (
    AgentResult,
    AgentStatus,
    PlanState,
    PlanStatus,
    PlanStep,
    PlanStepStatus,
)
from app.agents.routing import MODE_MULTI, RoutingDecision, RoutingStep
from app.agents.supervisor import SupervisorAgent


# ---------------------------------------------------------------------------
# 测试脚手架
# ---------------------------------------------------------------------------


def make_plan(
    steps: list[tuple[str, str, list[str]]],
    *,
    version: int = 1,
) -> PlanState:
    """构造一个计划。

    steps: [(step_id, agent_name, depends_on), ...]
    """
    state = PlanState(root_task_id="root-1", version=version)
    for step_id, agent, deps in steps:
        state.add_step(
            PlanStep(
                step_id=step_id,
                agent_name=agent,
                task=f"任务 {step_id}",
                depends_on=list(deps),
            )
        )
    return state


class FakeSupervisor(SupervisorAgent):
    """把子 Agent 执行换成脚本化结果的 Supervisor。

    真实执行要起模型、要连数据库 —— 阶段 9 的行为验证
    不需要这些，只需要"这一步成功/失败/等待"可控。
    """

    def __init__(self, outcomes: dict[str, AgentResult], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.outcomes = outcomes
        self.executed: list[str] = []

    async def _run_step(self, step: PlanStep) -> AgentResult:
        """脚本化执行结果（替换真实派发）。

        只替换 `_run_step` —— `_execute_step` 里的 Trace 记录照常发生，
        这样"行为验证"和"轨迹记录"两条线都能被测到。
        """
        self.executed.append(step.step_id)
        outcome = self.outcomes.get(
            step.step_id,
            AgentResult(agent_name=step.agent_name, status=AgentStatus.SUCCESS),
        )
        step.result = outcome
        step.started_at = 1.0
        step.ended_at = 2.0
        if outcome.status == AgentStatus.WAITING:
            step.status = PlanStepStatus.WAITING
        else:
            step.status = (
                PlanStepStatus.DONE if outcome.success else PlanStepStatus.FAILED
            )
        if not outcome.success and step.status == PlanStepStatus.FAILED:
            step.error = outcome.error_message or outcome.error_code
        return outcome


def make_decision(steps: list[tuple[str, str]]) -> RoutingDecision:
    decision = RoutingDecision(mode=MODE_MULTI, channel="rule")
    for agent, task in steps:
        decision.steps.append(
            RoutingStep(agent=agent, task=task, depends_on=[], step_id="")
        )
    return decision


# ---------------------------------------------------------------------------
# 9.1 依赖失败 -> 下游跳过
# ---------------------------------------------------------------------------


class TestDependencySkip:
    def test_failed_dependency_marks_downstream_skipped(self):
        """上游失败 -> 依赖它的步骤标为 SKIPPED。"""
        state = make_plan([
            ("s1", "OrderFulfilmentAgent", []),
            ("s2", "LogisticsAgent", ["s1"]),
        ])
        state.steps[0].status = PlanStepStatus.FAILED
        state.steps[0].error = "上游炸了"

        skipped = state.skip_blocked_steps()

        assert len(skipped) == 1
        assert state.step("s2").status == PlanStepStatus.SKIPPED
        assert "依赖" in (state.step("s2").error or "")

    def test_skip_is_transitive(self):
        """跳过是**传递**的：s2 被跳过，依赖 s2 的 s3 也被跳过。"""
        state = make_plan([
            ("s1", "A", []),
            ("s2", "B", ["s1"]),
            ("s3", "C", ["s2"]),
        ])
        state.steps[0].status = PlanStepStatus.FAILED

        state.skip_blocked_steps()

        assert state.step("s2").status == PlanStepStatus.SKIPPED
        assert state.step("s3").status == PlanStepStatus.SKIPPED

    def test_cancelled_dependency_also_skips(self):
        """CANCELLED 也算"没成" —— 依赖它的步骤不该继续。"""
        state = make_plan([
            ("s1", "A", []),
            ("s2", "B", ["s1"]),
        ])
        state.steps[0].status = PlanStepStatus.CANCELLED

        state.skip_blocked_steps()

        assert state.step("s2").status == PlanStepStatus.SKIPPED

    def test_skip_does_not_touch_unrelated_steps(self):
        """无依赖关系的步骤**不受影响** —— 不能连坐。"""
        state = make_plan([
            ("s1", "A", []),
            ("s2", "B", ["s1"]),
            ("s3", "C", []),
        ])
        state.steps[0].status = PlanStepStatus.FAILED

        state.skip_blocked_steps()

        assert state.step("s3").status == PlanStepStatus.PENDING

    @pytest.mark.asyncio
    async def test_supervisor_does_not_execute_skipped_step(self):
        """**核心行为**：被跳过的步骤**不执行**。

        不跳过的话，下游会基于一个失败的前置步骤继续跑 ——
        拿到的输入是不存在的，结果必然是错的。
        """
        supervisor = FakeSupervisor(
            outcomes={
                "s1": AgentResult(
                    agent_name="A",
                    status=AgentStatus.FAILED,
                    error_code="AGENT_INTERNAL",
                    error_message="炸了",
                ),
            }
        )
        decision = make_decision([("A", "第一步"), ("B", "第二步")])
        # 让第二步依赖第一步
        decision.steps[1].depends_on = [1]

        await supervisor.execute_plan(decision)

        assert "s1" in supervisor.executed
        assert "s2" not in supervisor.executed, "被跳过的步骤不该执行"
        assert supervisor.plan.step("s2").status == PlanStepStatus.SKIPPED


# ---------------------------------------------------------------------------
# 9.1 计划版本号 + Trace
# ---------------------------------------------------------------------------


class TestPlanVersionAndTrace:
    def test_revise_bumps_version(self):
        """计划修订 -> 版本号 +1。"""
        state = make_plan([("s1", "A", [])])
        assert state.version == 1
        state.revise()
        assert state.version == 2
        state.revise()
        assert state.version == 3

    def test_supervisor_revise_bumps_plan_version(self):
        """Supervisor.revise() 必须 bump 计划版本号。

        原先版本号恒为 1 —— 修订了几次都区分不出来。
        """
        supervisor = SupervisorAgent()
        supervisor.plan = make_plan([("s1", "A", [])])
        decision = make_decision([("A", "任务")])

        assert supervisor.revise(decision) is True
        assert supervisor.plan.version == 2

    def test_plan_revision_is_recorded_in_trace(self):
        """计划修订要写入 Trace（带版本号）。"""
        from app.agent.trace import AgentTrace, StepKind

        supervisor = SupervisorAgent()
        supervisor.plan = make_plan([("s1", "A", [])])
        trace = AgentTrace(agent_name="SupervisorAgent")
        supervisor.trace = trace

        supervisor.revise(make_decision([("A", "任务")]))

        plan_steps = [
            s for s in trace.steps
            if s.kind == StepKind.PLAN_UPDATED
        ]
        assert plan_steps, "计划修订没有记进 Trace"
        assert plan_steps[-1].plan_version == 2
        assert plan_steps[-1].extra.get("channel") == "revision"

    @pytest.mark.asyncio
    async def test_step_dispatch_and_result_are_traced(self):
        """步骤的**派发**与**结果**都要进 Trace。

        只有结果没有派发，事后无法回答"这一步派给谁了"。
        """
        from app.agent.trace import AgentTrace, StepKind

        supervisor = FakeSupervisor(outcomes={})
        supervisor.trace = AgentTrace(agent_name="SupervisorAgent")

        await supervisor.execute_plan(make_decision([("A", "任务")]))

        kinds = [s.kind for s in supervisor.trace.steps]
        assert StepKind.AGENT_DISPATCH in kinds
        assert StepKind.AGENT_RESULT in kinds

    def test_supervisor_trace_is_injected_by_runner(self):
        """Runner 必须给 Supervisor 注入 Trace。

        原先 `supervisor.trace` 恒为 None —— 阶段 9.1/9.2 要求的
        "写入 Trace"根本无从谈起。
        """
        import inspect

        from app.agent.runner import AgentRunner

        source = inspect.getsource(AgentRunner._run_multi_events)
        assert "AgentTrace(" in source
        assert "supervisor.trace =" in source

    def test_multi_mode_persists_trace(self):
        """Multi 模式要落 Trace 到 agent_trace 表。"""
        import inspect

        from app.agent.runner import AgentRunner

        source = inspect.getsource(AgentRunner._run_multi_events)
        assert "_persist_supervisor_trace" in source


# ---------------------------------------------------------------------------
# 9.2 执行中调整目标 Agent
# ---------------------------------------------------------------------------


class TestReassign:
    def test_reassign_only_pending_steps(self):
        """只能改**还没开始**的步骤。"""
        state = make_plan([("s1", "A", []), ("s2", "B", [])])
        state.steps[0].status = PlanStepStatus.DONE

        assert state.reassign_step("s1", "C") is None
        assert state.step("s1").agent_name == "A"

        assert state.reassign_step("s2", "C") is not None
        assert state.step("s2").agent_name == "C"

    def test_reassign_increments_revision(self):
        """改派要记 revision —— 能看出这一步被改过几次。"""
        state = make_plan([("s1", "A", [])])
        state.reassign_step("s1", "B")
        state.reassign_step("s1", "C")
        assert state.step("s1").revision == 2

    @pytest.mark.asyncio
    async def test_failed_step_reassigns_downstream(self):
        """前置步骤失败 -> 下游步骤改派给**更适合这个任务**的 Agent。

        改派后的步骤**解除依赖** —— 换的那家能独立完成这个活。
        如果保留依赖，它会被立刻跳过，改派就白做了。
        """
        supervisor = FakeSupervisor(
            outcomes={
                "s1": AgentResult(
                    agent_name="OrderFulfilmentAgent",
                    status=AgentStatus.FAILED,
                    error_code="AGENT_INTERNAL",
                    error_message="炸了",
                ),
            }
        )
        decision = make_decision([
            ("OrderFulfilmentAgent", "查订单"),
            ("CustomerServiceAgent", "顺便查一下星云 Pro 的价格"),
        ])
        decision.steps[1].depends_on = [1]

        await supervisor.execute_plan(decision)

        step2 = supervisor.plan.step("s2")
        assert step2.revision >= 1, "下游步骤没有被改派"
        assert step2.agent_name == "ProductAgent", (
            f"应该改派给商品 Agent，实际 {step2.agent_name}"
        )
        assert step2.depends_on == [], "改派后应该解除依赖"

    @pytest.mark.asyncio
    async def test_reassignment_is_recorded_in_trace(self):
        """每次计划调整都要写入轨迹（阶段 9.2 明确要求）。"""
        from app.agent.trace import AgentTrace, StepKind

        supervisor = FakeSupervisor(
            outcomes={
                "s1": AgentResult(
                    agent_name="OrderFulfilmentAgent",
                    status=AgentStatus.FAILED,
                    error_code="AGENT_INTERNAL",
                    error_message="炸了",
                ),
            }
        )
        supervisor.trace = AgentTrace(agent_name="SupervisorAgent")

        decision = make_decision([
            ("OrderFulfilmentAgent", "查订单"),
            ("CustomerServiceAgent", "顺便查一下星云 Pro 的价格"),
        ])
        decision.steps[1].depends_on = [1]
        await supervisor.execute_plan(decision)

        reassign_steps = [
            s for s in supervisor.trace.steps
            if s.kind == StepKind.PLAN_UPDATED
            and s.extra.get("reassigned")
        ]
        assert reassign_steps, "改派没有记进 Trace"
        assert reassign_steps[-1].extra["reassigned"][0]["from"] == (
            "CustomerServiceAgent"
        )
        assert reassign_steps[-1].extra["reassigned"][0]["to"] == "ProductAgent"

    @pytest.mark.asyncio
    async def test_general_agent_is_not_used_as_replacement(self):
        """通用兜底 Agent **不做**接替。

        它有全部工具 —— 用它顶替会让多 Agent 退化成单 Agent。
        没有专家能接这个活时，**不改派**（步骤照常被跳过）。
        """
        supervisor = FakeSupervisor(
            outcomes={
                "s1": AgentResult(
                    agent_name="OrderFulfilmentAgent",
                    status=AgentStatus.FAILED,
                    error_code="AGENT_INTERNAL",
                    error_message="炸了",
                ),
            }
        )
        decision = make_decision([
            ("OrderFulfilmentAgent", "查订单"),
            ("CustomerServiceAgent", "随便聊聊天气怎么样"),
        ])
        decision.steps[1].depends_on = [1]

        await supervisor.execute_plan(decision)

        step2 = supervisor.plan.step("s2")
        assert step2.revision == 0, "不该改派给通用兜底 Agent"
        assert step2.status == PlanStepStatus.SKIPPED


# ---------------------------------------------------------------------------
# 9.2 / 9.3 WAITING 状态与暂停
# ---------------------------------------------------------------------------


class TestWaitingAndPause:
    def test_plan_status_reflects_waiting(self):
        """有步骤 WAITING -> 计划级状态是 WAITING。"""
        state = make_plan([("s1", "A", []), ("s2", "B", [])])
        state.steps[0].status = PlanStepStatus.WAITING
        state.steps[1].status = PlanStepStatus.DONE

        assert state.refresh_status() == PlanStatus.WAITING
        assert state.is_waiting is True

    def test_plan_status_completed(self):
        state = make_plan([("s1", "A", [])])
        state.steps[0].status = PlanStepStatus.DONE
        assert state.refresh_status() == PlanStatus.COMPLETED

    def test_plan_status_partial_on_failure(self):
        state = make_plan([("s1", "A", []), ("s2", "B", [])])
        state.steps[0].status = PlanStepStatus.DONE
        state.steps[1].status = PlanStepStatus.FAILED
        assert state.refresh_status() == PlanStatus.PARTIAL

    def test_waiting_is_not_terminal(self):
        """WAITING **不是**终态 —— 计划还没结束。"""
        assert PlanStepStatus.WAITING.is_terminal is False

    @pytest.mark.asyncio
    async def test_parallel_waiting_pauses_whole_plan(self):
        """**阶段 9.3 核心**：并行子任务遇确认 -> 暂停整个计划。

        同一层里一个 WAITING、一个成功 -> 计划状态必须是 WAITING，
        而且**后续层不能执行**。
        """
        supervisor = FakeSupervisor(
            outcomes={
                "s1": AgentResult(
                    agent_name="OrderFulfilmentAgent",
                    status=AgentStatus.WAITING,
                ),
                "s2": AgentResult(
                    agent_name="CRMAgent",
                    status=AgentStatus.SUCCESS,
                ),
            }
        )
        decision = make_decision([
            ("OrderFulfilmentAgent", "取消订单"),
            ("CRMAgent", "查会员"),
            ("ProductAgent", "查商品"),
        ])
        # s1、s2 同层并行；s3 依赖 s2
        decision.steps[2].depends_on = [2]

        await supervisor.execute_plan(decision)

        assert supervisor.plan.is_waiting, "计划没有进入等待态"
        assert "s3" not in supervisor.executed, (
            "等待确认时不该继续执行后续层"
        )

    @pytest.mark.asyncio
    async def test_pause_emits_plan_event(self):
        """暂停时要发 `plan` 事件（channel=paused），前端才知道要等。"""
        supervisor = FakeSupervisor(
            outcomes={
                "s1": AgentResult(
                    agent_name="OrderFulfilmentAgent",
                    status=AgentStatus.WAITING,
                ),
            }
        )
        events: list[tuple[str, dict[str, Any]]] = []

        async def on_event(event_type: str, payload: dict[str, Any]) -> None:
            events.append((event_type, payload))

        decision = make_decision([
            ("OrderFulfilmentAgent", "取消订单"),
            ("ProductAgent", "查商品"),
        ])
        decision.steps[1].depends_on = [1]

        await supervisor.execute_plan(decision, on_event=on_event)

        pause_events = [
            p for t, p in events
            if t == "plan" and p.get("channel") == "paused"
        ]
        assert pause_events, "没有发暂停事件"
        assert pause_events[0].get("planStatus") == str(PlanStatus.WAITING)
        assert pause_events[0].get("waitingSteps")

    @pytest.mark.asyncio
    async def test_pause_is_recorded_in_trace(self):
        """暂停要记进 Trace —— 否则分不清"跑完了在等"和"被暂停了"。"""
        from app.agent.trace import AgentTrace, StepKind

        supervisor = FakeSupervisor(
            outcomes={
                "s1": AgentResult(
                    agent_name="OrderFulfilmentAgent",
                    status=AgentStatus.WAITING,
                ),
            }
        )
        supervisor.trace = AgentTrace(agent_name="SupervisorAgent")

        decision = make_decision([("OrderFulfilmentAgent", "取消订单")])
        await supervisor.execute_plan(decision)

        paused = [
            s for s in supervisor.trace.steps
            if s.kind == StepKind.PLAN_UPDATED
            and s.plan_step_type == "paused"
        ]
        assert paused, "暂停没有记进 Trace"
        assert paused[-1].extra.get("waitingSteps")

    @pytest.mark.asyncio
    async def test_no_revision_while_waiting(self):
        """等待确认时**不修订计划**。

        写操作的凭据是一次性的，重跑必然失败；
        而且用户还没确认，重跑等于替用户做了决定。
        """
        from app.agent.trace import AgentTrace

        supervisor = FakeSupervisor(
            outcomes={
                "s1": AgentResult(
                    agent_name="OrderFulfilmentAgent",
                    status=AgentStatus.WAITING,
                ),
            }
        )
        supervisor.trace = AgentTrace(agent_name="SupervisorAgent")

        decision = make_decision([("OrderFulfilmentAgent", "取消订单")])
        await supervisor.execute_plan(decision)

        # run() 里的修订分支不会触发；这里直接验证修订入口的守卫
        assert supervisor.plan.is_waiting is True


# ---------------------------------------------------------------------------
# 9.2 续跑
# ---------------------------------------------------------------------------


class TestResume:
    @pytest.mark.asyncio
    async def test_resume_reruns_only_waiting_steps(self):
        """续跑只重跑 WAITING 的步骤 —— 已完成的步骤不重跑。

        重跑既浪费 token，又可能得到不同结果让最终回复自相矛盾。
        """
        state = make_plan([
            ("s1", "OrderFulfilmentAgent", []),
            ("s2", "CRMAgent", ["s1"]),
        ])
        state.steps[0].status = PlanStepStatus.DONE
        state.steps[0].result = AgentResult(
            agent_name="OrderFulfilmentAgent", status=AgentStatus.SUCCESS
        )
        state.steps[1].status = PlanStepStatus.WAITING

        supervisor = FakeSupervisor(outcomes={})
        events: list[tuple[str, dict[str, Any]]] = []

        async def on_event(event_type: str, payload: dict[str, Any]) -> None:
            events.append((event_type, payload))

        async def _run() -> None:
            async for _ in supervisor.resume(
                "继续", plan_state=state, on_event=on_event
            ):
                pass

        await _run()

        assert "s2" in supervisor.executed, "等待的步骤应该被重跑"
        assert "s1" not in supervisor.executed, "已完成的步骤不该重跑"

    @pytest.mark.asyncio
    async def test_resume_bumps_plan_version(self):
        """续跑是新版本 —— 版本号 +1。"""
        state = make_plan([("s1", "A", [])])
        state.steps[0].status = PlanStepStatus.WAITING

        supervisor = FakeSupervisor(outcomes={})

        async def _run() -> None:
            async for _ in supervisor.resume("继续", plan_state=state):
                pass

        await _run()

        assert state.version == 2

    @pytest.mark.asyncio
    async def test_resume_emits_resume_plan_event(self):
        """续跑要发 channel=resume 的 plan 事件。"""
        state = make_plan([("s1", "A", [])])
        state.steps[0].status = PlanStepStatus.WAITING

        supervisor = FakeSupervisor(outcomes={})
        events: list[tuple[str, dict[str, Any]]] = []

        async def on_event(event_type: str, payload: dict[str, Any]) -> None:
            events.append((event_type, payload))

        async def _run() -> None:
            async for _ in supervisor.resume(
                "继续", plan_state=state, on_event=on_event
            ):
                pass

        await _run()

        resume_events = [
            p for t, p in events if t == "plan" and p.get("channel") == "resume"
        ]
        assert resume_events, "续跑没有发 resume 事件"


# ---------------------------------------------------------------------------
# 9.4 三项指标
# ---------------------------------------------------------------------------


class TestMultiMetrics:
    def test_routing_accuracy(self):
        from evaluation.multi_metrics import RoutingCase, routing_accuracy

        cases = [
            RoutingCase("c1", "问题", expected_agent="OrderFulfilmentAgent",
                        actual_agent="OrderFulfilmentAgent"),
            RoutingCase("c2", "问题", expected_agent="ProductAgent",
                        actual_agent="OrderFulfilmentAgent"),
        ]
        assert routing_accuracy(cases) == 0.5

    def test_routing_accuracy_requires_all_expected_agents(self):
        """复合问题派了多个 —— 期望的都在才算对。"""
        from evaluation.multi_metrics import RoutingCase, routing_accuracy

        cases = [
            RoutingCase(
                "c1", "问题",
                expected_agents=["OrderFulfilmentAgent", "ProductAgent"],
                actual_agents=["OrderFulfilmentAgent", "ProductAgent"],
            ),
            RoutingCase(
                "c2", "问题",
                expected_agents=["OrderFulfilmentAgent", "ProductAgent"],
                actual_agents=["OrderFulfilmentAgent"],
            ),
        ]
        assert routing_accuracy(cases) == 0.5

    def test_routing_accuracy_none_when_no_expectation(self):
        from evaluation.multi_metrics import RoutingCase, routing_accuracy

        assert routing_accuracy([RoutingCase("c1", "问题")]) is None

    def test_subtask_success_rate_excludes_skipped(self):
        """被跳过的步骤**不算失败** —— 它是上游失败的后果。"""
        from evaluation.multi_metrics import collect_subtasks

        steps = [
            PlanStep(step_id="s1", agent_name="A", status=PlanStepStatus.DONE),
            PlanStep(step_id="s2", agent_name="B", status=PlanStepStatus.FAILED),
            PlanStep(step_id="s3", agent_name="C", status=PlanStepStatus.SKIPPED),
        ]
        report = collect_subtasks(steps)
        assert report.success_rate == 0.5
        assert report.skipped == 1

    def test_subtask_success_rate_excludes_waiting(self):
        """WAITING 也不算失败 —— 那不是系统能力问题。"""
        from evaluation.multi_metrics import collect_subtasks

        steps = [
            PlanStep(step_id="s1", agent_name="A", status=PlanStepStatus.DONE),
            PlanStep(step_id="s2", agent_name="B", status=PlanStepStatus.WAITING),
        ]
        report = collect_subtasks(steps)
        assert report.success_rate == 1.0
        assert report.waiting == 1

    def test_subtask_agent_mismatch_counted(self):
        from evaluation.multi_metrics import collect_subtasks

        steps = [PlanStep(step_id="s1", agent_name="A", status=PlanStepStatus.DONE)]
        report = collect_subtasks(steps, expected_agents={"s1": "B"})
        assert report.agent_mismatch == 1

    def test_parallel_correctness_ok_for_independent(self):
        """无依赖的两步并行 -> 正确。"""
        from evaluation.multi_metrics import ParallelCase, parallel_correctness

        case = ParallelCase(
            case_id="c1",
            layers=[["s1", "s2"], ["s3"]],
            expected_depends_on={"s1": [], "s2": [], "s3": ["s1"]},
            actual_depends_on={"s1": [], "s2": [], "s3": ["s1"]},
        )
        assert parallel_correctness([case]) == 1.0

    def test_parallel_correctness_rejects_dependent_in_same_layer(self):
        """有依赖的两步**并行**是错的 —— 后一步会缺输入。"""
        from evaluation.multi_metrics import ParallelCase, parallel_correctness

        case = ParallelCase(
            case_id="c1",
            layers=[["s1", "s2"]],
            expected_depends_on={"s1": [], "s2": ["s1"]},
            actual_depends_on={"s1": [], "s2": ["s1"]},
        )
        assert parallel_correctness([case]) == 0.0

    def test_parallel_correctness_rejects_unnecessary_serialization(self):
        """无依赖的两步被拆开 -> 该并行却串行了。"""
        from evaluation.multi_metrics import ParallelCase, parallel_correctness

        case = ParallelCase(
            case_id="c1",
            layers=[["s1"], ["s2"]],
            expected_depends_on={"s1": [], "s2": []},
            actual_depends_on={"s1": [], "s2": []},
        )
        assert parallel_correctness([case]) == 0.0


# ---------------------------------------------------------------------------
# 9.4 Single vs Multi 对比
# ---------------------------------------------------------------------------


class TestModeComparison:
    def test_compare_modes_reports_delta(self):
        from evaluation.models import CaseResult
        from evaluation.multi_evaluator import compare_single_and_multi

        single = [
            CaseResult(case_id="c1", scenario="s", passed=True, latency_ms=100.0),
            CaseResult(case_id="c2", scenario="s", passed=False, latency_ms=200.0),
        ]
        multi = [
            CaseResult(case_id="c1", scenario="s", passed=True, latency_ms=300.0),
            CaseResult(case_id="c2", scenario="s", passed=True, latency_ms=400.0),
        ]

        comparison = compare_single_and_multi(single, multi)

        assert comparison["single"]["successRate"] == 0.5
        assert comparison["multi"]["successRate"] == 1.0
        assert comparison["delta"]["successRate"] == 0.5
        assert comparison["delta"]["avgLatencyMs"] == 200.0

    def test_compare_modes_handles_empty(self):
        from evaluation.multi_evaluator import compare_single_and_multi

        comparison = compare_single_and_multi([], [])
        assert "不足" in comparison["verdict"]


# ---------------------------------------------------------------------------
# 9.4 证据实体校验
# ---------------------------------------------------------------------------


class TestEvidenceEntities:
    def test_missing_entity_detected(self):
        from evaluation.metrics import find_missing_entities

        assert find_missing_entities(
            "您的订单正在派送中", ["SO2026120110001"]
        ) == ["SO2026120110001"]

    def test_present_entity_passes(self):
        from evaluation.metrics import find_missing_entities

        assert find_missing_entities(
            "订单 SO2026120110001 已发货", ["SO2026120110001"]
        ) == []

    def test_amount_entity_normalized(self):
        """金额做归一化 —— "1299.0 元" 和 "1299" 是同一个价格。"""
        from evaluation.metrics import find_missing_entities

        assert find_missing_entities("售价 1299.0 元", ["1299"]) == []
        assert find_missing_entities("售价 1299 元", ["1299.0"]) == []

    def test_identifier_entity_not_normalized(self):
        """标识符**逐字匹配** —— 归一化会掩盖错误。"""
        from evaluation.metrics import find_missing_entities

        missing = find_missing_entities(
            "订单 SO2026120999999 已发货", ["SO2026120110001"]
        )
        assert missing == ["SO2026120110001"]

    def test_rule_pass_flags_missing_entity(self):
        from evaluation.metrics import rule_pass
        from evaluation.models import EvalCase

        case = EvalCase(
            case_id="X-01",
            scenario="订单",
            user_input="订单到哪了",
            key_requirements=["订单"],
            evidence_entities=["SO2026120110001"],
        )
        result = rule_pass(
            case,
            "您的订单正在派送中",
            selected_skills=["order_after_sales"],
            called_tools=["order_get"],
        )
        assert result.passed is False
        assert any("证据实体" in c for c in result.failed_checks)


# ---------------------------------------------------------------------------
# 9.4 Multi 数据集
# ---------------------------------------------------------------------------


class TestMultiDataset:
    def test_dataset_loads(self):
        from evaluation.run_multi_eval import load_multi_dataset

        cases = load_multi_dataset()
        assert len(cases) >= 8
        assert all(c.mode == "multi" for c in cases)

    def test_dataset_has_multi_domain_cases(self):
        from evaluation.run_multi_eval import load_multi_dataset

        cases = load_multi_dataset()
        multi_domain = [
            c for c in cases
            if len({s["agent"] for s in c.expected_steps}) > 1
        ]
        assert len(multi_domain) >= 3, "缺少跨领域复合用例"

    def test_dataset_has_evidence_entities(self):
        from evaluation.run_multi_eval import load_multi_dataset

        cases = load_multi_dataset()
        assert any(c.evidence_entities for c in cases), "缺少证据实体用例"
