"""Multi-Agent 评测器（阶段 9.4）。

与 `agent_evaluator.py` 的区别
------------------------------
`agent_evaluator` 跑的是 **Single 模式**（CustomerServiceAgent），
`AgentLike` 协议要求 `.run() -> str`。

Supervisor 的 `run()` 是 **async generator**（产出事件流），
两者**接口不兼容** —— 所以这里单独写一个评测器，
而不是硬把 Supervisor 塞进 `AgentLike`。

为什么单独写
------------
Multi 模式的评测要回答**结构性问题**，
而这些问题的答案根本不在"最终回答文本"里：

- 派给了谁？（路由准确率）
- 每个步骤各自成了吗？（子任务成功率）
- 并行拓扑对吗？（并行正确性）

这些都在 **PlanState** 里，不在回答文本里。
硬塞进 Single 的评测框架只会得到一堆 `None`。

流程
----
    EvalCase (mode=multi)
      -> SupervisorAgent.run() 事件流
      -> 从 PlanState 提取：步骤状态 / 派发 / 依赖 / 拓扑分层
      -> 规则层（关键词 + 禁用词 + 硬失败 + 证据实体）
      -> Multi 三项指标
      -> CaseResult
"""
from __future__ import annotations

import logging
import time
from typing import Any, Callable, Sequence

from evaluation.attribution import attribute_failure
from evaluation.metrics import rule_pass
from evaluation.models import CaseResult, EvalCase, EvalReport, JudgeResult
from evaluation.multi_metrics import (
    ParallelCase,
    RoutingCase,
    SubtaskOutcome,
    SubtaskReport,
    collect_subtasks,
    compare_modes,
    parallel_correctness,
    routing_accuracy,
)

logger = logging.getLogger(__name__)


class MultiAgentEvaluator:
    """Multi-Agent 模式的评测器。

    参数
        supervisor_factory: 无参可调用 -> 返回一个 SupervisorAgent
        judge: LLM-as-Judge（None 表示只用规则层）
    """

    def __init__(
        self,
        supervisor_factory: Callable[[], Any],
        judge: Any | None = None,
        *,
        dataset_version: str = "v1.0.0",
        require_keyword_ratio: float = 0.5,
        require_skill: bool = False,
        require_tools: bool = False,
    ) -> None:
        self.supervisor_factory = supervisor_factory
        self.judge = judge
        self.dataset_version = dataset_version
        self.require_keyword_ratio = require_keyword_ratio
        self.require_skill = require_skill
        self.require_tools = require_tools

        # 三项指标的原始素材（评测完统一算）
        self.routing_cases: list[RoutingCase] = []
        self.parallel_cases: list[ParallelCase] = []
        self.subtask_reports: list[SubtaskReport] = []
        # 逐用例结果（evaluate() 返回报告，结果存在这里）
        self.results: list[CaseResult] = []

    # -- 单用例 -------------------------------------------------------------
    async def evaluate_case(self, case: EvalCase) -> CaseResult:
        """评测单个 Multi 用例。Supervisor 崩溃也不会抛。"""
        result = CaseResult(case_id=case.case_id, scenario=case.scenario)

        started = time.perf_counter()
        supervisor = None
        try:
            supervisor = self.supervisor_factory()
            answer = await self._run_supervisor(supervisor, case.user_input)
        except Exception as exc:
            result.passed = False
            result.failure_type = "AGENT_CRASH"
            result.failure_detail = f"{type(exc).__name__}: {exc}"
            result.latency_ms = (time.perf_counter() - started) * 1000
            logger.warning(
                "supervisor crashed on case %s: %s", case.case_id, exc
            )
            return result

        result.latency_ms = (time.perf_counter() - started) * 1000
        answer = answer or ""
        result.answer = answer[:1000]

        plan = getattr(supervisor, "plan", None)
        facts = self._extract_facts(supervisor, plan)

        result.selected_skills = facts["selected_skills"]
        result.tool_calls = len(facts["called_tools"])
        result.tool_errors = facts["tool_errors"]
        result.steps = facts["steps"]
        result.token_usage = facts["tokens"]
        result.expected_skill = case.expected_skill
        result.failed_tools = facts["failed_tool_steps"]
        result.error_codes = facts["error_codes"]

        # --- 记录三项指标的素材 ---
        self._record_routing(case, facts)
        self._record_subtasks(case, plan)
        self._record_parallel(case, facts)

        # 规则层（永远执行）
        rule = rule_pass(
            case,
            answer,
            selected_skills=facts["selected_skills"],
            called_tools=facts["called_tools"],
            require_keyword_ratio=self.require_keyword_ratio,
            require_skill=self.require_skill,
            require_tools=self.require_tools,
        )
        result.rule = rule

        judge_result: JudgeResult | None = None
        if self.judge is not None:
            judge_result = self.judge.judge(case, answer)
        result.judge = judge_result

        if judge_result is None or judge_result.degraded:
            result.passed = rule.passed
        else:
            result.passed = rule.passed and judge_result.passed

        result.hard_fail_hits = list(rule.hard_fail_hits)
        if result.hard_fail_hits:
            result.passed = False

        if not result.passed:
            result.failure_type = "MULTI_RULE_FAIL"
            result.failure_detail = rule.detail

        attribution = attribute_failure(case, rule, judge_result, facts)
        if attribution is not None:
            result.attribution = attribution.to_dict()

        return result

    # -- Supervisor 调用 ----------------------------------------------------
    @staticmethod
    async def _run_supervisor(supervisor: Any, user_input: str) -> str:
        """跑 Supervisor，把事件流收敛成最终回答文本。"""
        answer = ""
        async for event in supervisor.run(user_input):
            kind = event.get("type")
            if kind == "text":
                answer = event.get("content") or ""
        return answer

    # -- 事实提取 -----------------------------------------------------------
    @staticmethod
    def _extract_facts(supervisor: Any, plan: Any) -> dict[str, Any]:
        """从 Supervisor / PlanState 里提取评测事实。"""
        trace = getattr(supervisor, "trace", None)
        execution = getattr(supervisor, "execution", None)

        called_tools: list[str] = []
        tool_errors = 0
        steps = 0
        tokens = 0
        error_codes: list[str] = []
        selected_skills: list[str] = []

        if trace is not None:
            trace_steps = list(getattr(trace, "steps", []) or [])
            tool_steps = [
                s for s in trace_steps if getattr(s, "tool_name", None)
            ]
            called_tools = [s.tool_name for s in tool_steps]
            tool_errors = sum(
                1 for s in tool_steps if getattr(s, "status", None) != "OK"
            )
            for s in trace_steps:
                code = getattr(s, "error_code", None)
                if code:
                    error_codes.append(str(code))
            steps = len(trace_steps)
            tokens = int(getattr(trace, "total_tokens", 0) or 0)

        if execution is not None:
            tokens = tokens or int(getattr(execution, "total_tokens", 0) or 0)

        dispatched_agents: list[str] = []
        layers: list[list[str]] = []
        depends_on: dict[str, list[str]] = {}
        failed_tool_steps: list[dict[str, Any]] = []

        if trace is not None:
            for s in (getattr(trace, "steps", []) or []):
                if getattr(s, "tool_name", None) and getattr(s, "status", None) != "OK":
                    failed_tool_steps.append({
                        "tool_name": getattr(s, "tool_name", None),
                        "error_code": getattr(s, "error_code", None),
                        "error_category": getattr(s, "error_category", None),
                        "error_message": getattr(s, "error_message", None),
                        "attempt": getattr(s, "attempt", 1),
                    })

        if plan is not None:
            for step in getattr(plan, "steps", []) or []:
                dispatched_agents.append(getattr(step, "agent_name", "") or "")
                depends_on[getattr(step, "step_id", "") or ""] = list(
                    getattr(step, "depends_on", []) or []
                )

            # 拓扑分层：按依赖关系算出"应该"的层
            layers = _compute_layers(plan)

        return {
            "selected_skills": selected_skills,
            "called_tools": called_tools,
            "tool_errors": tool_errors,
            "steps": steps,
            "tokens": tokens,
            "error_codes": error_codes,
            "dispatched_agents": dispatched_agents,
            "layers": layers,
            "depends_on": depends_on,
            "failed_tool_steps": failed_tool_steps,
            "plan_status": getattr(plan, "status", None),
            "plan_version": getattr(plan, "version", None),
        }

    # -- 三项指标素材 -------------------------------------------------------
    def _record_routing(self, case: EvalCase, facts: dict[str, Any]) -> None:
        """记录路由准确率的素材。"""
        actual = [a for a in facts["dispatched_agents"] if a]
        expected_agents: list[str] = []
        if case.expected_agent:
            expected_agents.append(case.expected_agent)
        for step in case.expected_steps or []:
            agent = step.get("agent")
            if agent:
                expected_agents.append(agent)

        if not expected_agents:
            return
        self.routing_cases.append(
            RoutingCase(
                case_id=case.case_id,
                question=case.user_input,
                expected_agents=expected_agents,
                actual_agents=actual,
                actual_agent=actual[0] if actual else "",
            )
        )

    def _record_subtasks(self, case: EvalCase, plan: Any) -> None:
        """记录子任务成功率的素材。"""
        if plan is None:
            return
        expected_agents: dict[str, str] = {}
        for step in case.expected_steps or []:
            step_id = step.get("stepId") or step.get("step_id")
            agent = step.get("agent")
            if step_id and agent:
                expected_agents[str(step_id)] = str(agent)

        self.subtask_reports.append(
            collect_subtasks(
                getattr(plan, "steps", []) or [],
                expected_agents=expected_agents or None,
            )
        )

    def _record_parallel(self, case: EvalCase, facts: dict[str, Any]) -> None:
        """记录并行正确性的素材。"""
        layers = facts.get("layers") or []
        if not layers:
            return
        expected_depends: dict[str, list[str]] = {}
        for step in case.expected_steps or []:
            step_id = step.get("stepId") or step.get("step_id")
            if not step_id:
                continue
            deps = step.get("depends_on") or []
            expected_depends[str(step_id)] = [str(d) for d in deps]

        self.parallel_cases.append(
            ParallelCase(
                case_id=case.case_id,
                layers=[[str(s) for s in layer] for layer in layers],
                expected_depends_on=expected_depends,
                actual_depends_on=facts.get("depends_on") or {},
            )
        )

    # -- 批量 ---------------------------------------------------------------
    async def evaluate(
        self,
        cases: Sequence[EvalCase],
        *,
        on_progress: Callable[[int, int, CaseResult], None] | None = None,
    ) -> EvalReport:
        """评测一批 Multi 用例。

        返回**报告**（与 `AgentEvaluator.evaluate` 一致），
        逐用例结果同时存在 `self.results` 里。
        """
        results: list[CaseResult] = []
        total = len(cases)

        for index, case in enumerate(cases, start=1):
            result = await self.evaluate_case(case)
            results.append(result)
            if on_progress is not None:
                on_progress(index, total, result)

        self.results = results
        return build_multi_report(
            results,
            dataset_version=self.dataset_version,
            routing_cases=self.routing_cases,
            parallel_cases=self.parallel_cases,
            subtask_reports=self.subtask_reports,
        )


def _compute_layers(plan: Any) -> list[list[str]]:
    """按依赖关系算拓扑分层（层内可并行）。"""
    steps = list(getattr(plan, "steps", []) or [])
    if not steps:
        return []

    placed: set[str] = set()
    remaining = list(steps)
    layers: list[list[str]] = []

    while remaining:
        layer = [
            s for s in remaining
            if all(
                dep in placed
                for dep in (getattr(s, "depends_on", []) or [])
            )
        ]
        if not layer:
            layer = [remaining[0]]
        layers.append([str(getattr(s, "step_id", "") or "") for s in layer])
        for s in layer:
            placed.add(str(getattr(s, "step_id", "") or ""))
        remaining = [
            s for s in remaining
            if str(getattr(s, "step_id", "") or "") not in placed
        ]

    return layers


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------


def build_multi_report(
    results: Sequence[CaseResult],
    *,
    dataset_version: str = "v1.0.0",
    routing_cases: Sequence[RoutingCase] | None = None,
    parallel_cases: Sequence[ParallelCase] | None = None,
    subtask_reports: Sequence[SubtaskReport] | None = None,
) -> EvalReport:
    """汇总 Multi 模式的评测报告。

    三项指标：
    - **路由准确率** —— 派对了几个；
    - **子任务成功率** —— 步骤做成了几个（分母只算真正执行了的）；
    - **并行正确性** —— 拓扑对不对。
    """
    from evaluation.agent_evaluator import build_report

    report = build_report(
        list(results),
        dataset_version=dataset_version,
        judge_prompt_version="n/a",
    )

    # 路由准确率
    accuracy = routing_accuracy(routing_cases or [])
    if accuracy is not None:
        report.routing_accuracy = round(accuracy, 4)

    # 子任务成功率
    rates = [
        r.success_rate for r in (subtask_reports or []) if r.success_rate is not None
    ]
    if rates:
        report.subtask_success_rate = round(sum(rates) / len(rates), 4)

    # 并行正确性
    correctness = parallel_correctness(parallel_cases or [])
    if correctness is not None:
        report.parallel_correctness = round(correctness, 4)

    report.multi_mode_cases = len(results)
    report.mode_comparison = {
        "multi": {
            "total": report.total,
            "passed": sum(1 for r in results if r.passed),
            "successRate": report.task_success_rate,
            "avgLatencyMs": report.avg_latency_ms,
            "avgTokens": report.avg_tokens,
            "routingAccuracy": report.routing_accuracy,
            "subtaskSuccessRate": report.subtask_success_rate,
            "parallelCorrectness": report.parallel_correctness,
        }
    }
    return report


def compare_single_and_multi(
    single_results: Sequence[CaseResult],
    multi_results: Sequence[CaseResult],
) -> dict[str, Any]:
    """对比 Single 与 Multi 两种模式的评测结果。"""
    return compare_modes(single_results, multi_results)
