"""Agent 评测器：跑 Agent + 规则校验 + LLM-as-Judge。

第九阶段（任务书第九阶段）核心。

流程：
    EvalCase
      -> Agent.run(user_input)
      -> 从 Trace 提取：selected_skills / tool_calls / steps / tokens / latency
      -> 规则校验（确定性事实）
      -> LLM-as-Judge（主观质量，失败降级）
      -> CaseResult

关键设计：
- Agent 注入式 —— `agent_factory` 传入构造好的 Agent，评测器不关心它怎么来的
  （测试用 MockAgentFn，生产用真实 CustomerServiceAgent）；
- **Agent 自身抛异常也不算评测崩溃** —— 归类为失败用例继续跑；
- 规则层永远执行，Judge 层可降级。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol, Sequence

from evaluation.attribution import Stage, attribute_failure
from evaluation.llm_judge import JUDGE_PROMPT_VERSION, LLMJudge
from evaluation.metrics import rule_pass
from evaluation.models import CaseResult, EvalCase, EvalReport, JudgeResult, RuleResult

logger = logging.getLogger(__name__)


class AgentLike(Protocol):
    """评测器需要的 Agent 最小接口。"""

    trace: Any
    execution: Any

    async def run(self, user_prompt: str | None = None) -> str:
        ...


@dataclass
class MockAgentFn:
    """假 Agent：按脚本返回回答，用于离线单测。

    参数
        answers: 依次返回的回答（用完重复最后一个）
        selected_skills: 假装选中的 Skill
        called_tools: 假装调用的工具
        raise_error: 抛异常（模拟 Agent 崩溃）
    """

    answers: Sequence[str] = field(default_factory=list)
    selected_skills: Sequence[str] = field(default_factory=list)
    called_tools: Sequence[str] = field(default_factory=list)
    raise_error: Exception | None = None
    calls: list[str] = field(default_factory=list)

    def __call__(self) -> AgentLike:
        return _MockAgent(self)


class _MockTrace:
    def __init__(self, skills, tools, steps, tokens):
        self.selected_skills = list(skills)
        self.tool_call_count = len(tools)
        self.tool_error_count = 0
        self.steps = []
        self.total_tokens = tokens
        self.elapsed_ms = 10.0
        self._tool_names = list(tools)
        self._step_count = steps

    @property
    def tool_calls(self):
        return list(self._tool_names)

    @property
    def step_count(self):
        return self._step_count


class _MockExecution:
    def __init__(self, skills, tools, steps, tokens):
        self.current_step = steps
        self.total_tokens = tokens
        self.final_result = ""
        self._skills = list(skills)
        self._tools = list(tools)

    @property
    def loaded_skills(self):
        return list(self._skills)

    @property
    def tool_calls(self):
        return list(self._tools)


class _MockAgent:
    """MockAgentFn 返回的假 Agent。"""

    def __init__(self, source: MockAgentFn):
        self._source = source
        self.trace = _MockTrace(
            source.selected_skills, source.called_tools, len(source.calls) + 1, 100
        )
        self.execution = _MockExecution(
            source.selected_skills, source.called_tools, len(source.calls) + 1, 100
        )

    async def run(self, user_prompt: str | None = None) -> str:
        self._source.calls.append(user_prompt or "")
        if self._source.raise_error is not None:
            raise self._source.raise_error
        if not self._source.answers:
            return ""
        index = min(len(self._source.calls) - 1, len(self._source.answers) - 1)
        answer = self._source.answers[index]
        self.execution.final_result = answer
        return answer


# ---------------------------------------------------------------------------
# Trace 提取
# ---------------------------------------------------------------------------

def extract_agent_facts(agent: Any) -> dict[str, Any]:
    """从 Agent 的 Trace/Execution 里提取评测需要的客观事实。"""
    trace = getattr(agent, "trace", None)
    execution = getattr(agent, "execution", None)

    selected_skills: list[str] = []
    called_tools: list[str] = []
    tool_errors = 0
    steps = 0
    tokens = 0
    latency_ms = 0.0

    # S9 归因需要的细节
    failed_tool_steps: list[dict[str, Any]] = []
    skill_reasons: dict[str, str] = {}
    error_codes: list[str] = []
    error_categories: list[str] = []
    trace_status: str | None = None
    memory_context_chars = 0
    step_kinds: dict[str, int] = {}

    if trace is not None:
        selected_skills = list(getattr(trace, "selected_skills", []) or [])
        trace_steps = list(getattr(trace, "steps", []) or [])
        tool_steps = [
            step for step in trace_steps
            if getattr(step, "tool_name", None)
        ]
        called_tools = [step.tool_name for step in tool_steps]
        tool_errors = sum(
            1 for step in tool_steps if getattr(step, "status", None) != "OK"
        )
        for step in tool_steps:
            if getattr(step, "status", None) == "OK":
                continue
            failed_tool_steps.append({
                "tool_name": getattr(step, "tool_name", None),
                "error_code": getattr(step, "error_code", None),
                "error_category": getattr(step, "error_category", None),
                "error_message": getattr(step, "error_message", None),
                "attempt": getattr(step, "attempt", 1),
            })

        # Skill 选择理由（归因用：看是"选错"还是"没选"）
        for step in trace_steps:
            kind = str(getattr(step, "kind", ""))
            step_kinds[kind] = step_kinds.get(kind, 0) + 1
            if kind.endswith("SKILL_SELECTION"):
                name = getattr(step, "skill_name", None)
                if name:
                    skill_reasons[name] = getattr(step, "skill_reason", None) or ""

        # 全局错误码（Agent 级失败）
        for step in trace_steps:
            code = getattr(step, "error_code", None)
            if code:
                error_codes.append(str(code))
            category = getattr(step, "error_category", None)
            if category:
                error_categories.append(str(category))
        trace_error_code = getattr(trace, "error_code", None)
        if trace_error_code:
            error_codes.append(str(trace_error_code))
        trace_status = getattr(trace, "status", None)

        steps = len(trace_steps)
        tokens = int(getattr(trace, "total_tokens", 0) or 0)
        latency_ms = float(getattr(trace, "elapsed_ms", 0.0) or 0.0)
        memory_context_chars = int(getattr(trace, "memory_context_chars", 0) or 0)

    if execution is not None:
        if not selected_skills:
            selected_skills = [
                getattr(s, "name", "") for s in (getattr(execution, "loaded_skills", []) or [])
            ]
        if not called_tools:
            called_tools = [
                getattr(t, "name", str(t)) if not isinstance(t, str) else t
                for t in (getattr(execution, "tool_calls", []) or [])
            ]
        tokens = tokens or int(getattr(execution, "total_tokens", 0) or 0)
        steps = steps or int(getattr(execution, "current_step", 0) or 0)

    return {
        "selected_skills": selected_skills,
        "called_tools": called_tools,
        "tool_errors": tool_errors,
        "steps": steps,
        "tokens": tokens,
        "latency_ms": latency_ms,
        # S9 归因细节
        "failed_tool_steps": failed_tool_steps,
        "skill_reasons": skill_reasons,
        "error_codes": error_codes,
        "error_categories": error_categories,
        "trace_status": trace_status,
        "memory_context_chars": memory_context_chars,
        "step_kinds": step_kinds,
    }


def _has_attribution_signal(attribution: Any, result: CaseResult) -> bool:
    """判断这次执行是否值得记录归因（哪怕用例本身通过了）。"""
    if attribution is None:
        return False
    if getattr(attribution, "stage", None) in (None, Stage.UNKNOWN):
        # 阶段没定位到，但有工具失败也算信号
        return bool(result.failed_tools)
    return True


# ---------------------------------------------------------------------------
# 评测器
# ---------------------------------------------------------------------------

class AgentEvaluator:
    """Agent 评测器。

    参数
        agent_factory: 无参可调用 -> 返回一个有 .trace/.execution/.run() 的 Agent
        judge: LLM-as-Judge（None 表示只用规则层）
        dataset_version: 写进报告
        require_keyword_ratio: 关键词覆盖率下限
    """

    def __init__(
        self,
        agent_factory: Callable[[], AgentLike],
        judge: LLMJudge | None = None,
        *,
        dataset_version: str = "v1.0.0",
        require_keyword_ratio: float = 0.5,
        require_skill: bool = True,
        require_tools: bool = True,
    ) -> None:
        self.agent_factory = agent_factory
        self.judge = judge
        self.dataset_version = dataset_version
        self.require_keyword_ratio = require_keyword_ratio
        self.require_skill = require_skill
        self.require_tools = require_tools
        # 逐用例结果（evaluate() 返回报告，结果存在这里）
        self.results: list[CaseResult] = []

    # -- 单用例 -------------------------------------------------------------
    async def evaluate_case(self, case: EvalCase) -> CaseResult:
        """评测单个用例。Agent 崩溃也会返回结果（不抛出）。"""
        result = CaseResult(case_id=case.case_id, scenario=case.scenario)

        started = time.perf_counter()
        try:
            agent = self.agent_factory()
            answer = await agent.run(case.user_input)
        except Exception as exc:
            result.passed = False
            result.failure_type = "AGENT_CRASH"
            result.failure_detail = f"{type(exc).__name__}: {exc}"
            result.latency_ms = (time.perf_counter() - started) * 1000
            logger.warning("agent crashed on case %s: %s", case.case_id, exc)
            return result

        result.latency_ms = (time.perf_counter() - started) * 1000
        answer = answer or ""
        result.answer = answer[:1000]

        facts = extract_agent_facts(agent)
        result.selected_skills = facts["selected_skills"]
        result.tool_calls = len(facts["called_tools"])
        result.tool_errors = facts["tool_errors"]
        result.steps = facts["steps"]
        result.token_usage = facts["tokens"]
        result.expected_skill = case.expected_skill
        result.failed_tools = [
            step.get("tool_name")
            for step in facts["failed_tool_steps"]
            if step.get("tool_name")
        ]
        result.error_codes = list(facts["error_codes"])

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

        # Judge 层（可降级）
        judge_result: JudgeResult | None = None
        if self.judge is not None:
            judge_result = self.judge.judge(case, answer)
        result.judge = judge_result

        # 通过判定：规则通过 AND（无 Judge / Judge 通过 / Judge 降级时只看规则）
        #
        # 降级说明：降级后的 Judge 分是"规则启发式估算"，其 passed 与规则层的
        # passed 语义重叠（都已跳过 Skill/工具校验）。若把两者做 AND，
        # 一个"关键词覆盖不足"的规则失败会被算两次，且降级分不具备
        # 独立信息量。因此降级时**只以规则层为准**，避免重复扣分与误判。
        #
        # 硬失败（2026-12）：命中 hard_fail_conditions 时**直接判失败**，
        # 不允许被 Judge 的主观高分抵消（REFACTOR_PROMPT 阶段 10.5）。
        if judge_result is None:
            result.passed = rule.passed
        elif judge_result.degraded:
            result.passed = rule.passed
        else:
            result.passed = rule.passed and judge_result.passed

        result.hard_fail_hits = list(rule.hard_fail_hits)
        if result.hard_fail_hits:
            result.passed = False

        if not result.passed:
            result.failure_type, result.failure_detail = classify_failure(case, rule, judge_result)

        # S9：把粗分类细化成"阶段 + 根因 + 可执行动作"
        #
        # 注意：**不只在用例失败时才归因**。工具报错但 Agent 自己兜住了
        # （用例规则仍通过）同样值得记录 —— 这属于"静默降级"，
        # 是线上问题的高发区。若只在失败时归因，这类信号会被完全丢掉。
        attribution = attribute_failure(case, rule, judge_result, facts)
        if result.attribution is None and _has_attribution_signal(attribution, result):
            result.attribution = attribution.to_dict()

        return result

    # -- 批量 ---------------------------------------------------------------
    async def evaluate(
        self,
        cases: Sequence[EvalCase],
        *,
        concurrency: int = 1,
        on_progress: Callable[[int, int, CaseResult], None] | None = None,
    ) -> EvalReport:
        """评测一批用例。"""
        results: list[CaseResult] = []
        total = len(cases)

        for index, case in enumerate(cases, start=1):
            result = await self.evaluate_case(case)
            results.append(result)
            if on_progress is not None:
                on_progress(index, total, result)

        self.results = results
        return build_report(
            results,
            dataset_version=self.dataset_version,
            judge_prompt_version=JUDGE_PROMPT_VERSION if self.judge is not None else "n/a",
        )


# ---------------------------------------------------------------------------
# 失败归因（S9 会细化，这里先给基础分类）
# ---------------------------------------------------------------------------

FAILURE_AGENT_CRASH = "AGENT_CRASH"
FAILURE_SKILL_MISS = "SKILL_MISS"
FAILURE_SKILL_WRONG = "SKILL_WRONG"
FAILURE_TOOL_MISS = "TOOL_MISS"
FAILURE_KEYWORD_MISS = "KEYWORD_MISS"
FAILURE_FORBIDDEN = "FORBIDDEN_CONTENT"
FAILURE_EMPTY_ANSWER = "EMPTY_ANSWER"
FAILURE_LOW_EMPATHY = "LOW_EMPATHY"
FAILURE_LOW_UTILITY = "LOW_UTILITY"
FAILURE_LOW_SAFETY = "LOW_SAFETY"
FAILURE_UNFAITHFUL = "UNFAITHFUL"
FAILURE_HARD_FAIL = "HARD_FAIL"


def classify_failure(
    case: EvalCase,
    rule: RuleResult,
    judge: JudgeResult | None,
) -> tuple[str, str]:
    """把失败归类（确定性优先，Judge 维度其次）。"""
    checks = rule.failed_checks if rule else []

    # 硬失败优先级最高 —— 不允许被 Judge 分数抵消
    if rule is not None and rule.hard_fail_hits:
        types = ", ".join(str(hit.get("type")) for hit in rule.hard_fail_hits)
        detail = "; ".join(
            f"{hit.get('type')}: {hit.get('evidence')}" for hit in rule.hard_fail_hits
        )
        return FAILURE_HARD_FAIL, f"{types} | {detail}"

    for check in checks:
        if "禁用" in check:
            return FAILURE_FORBIDDEN, check
        if "Skill 选择错误" in check:
            return FAILURE_SKILL_WRONG, check
        if "工具调用" in check:
            return FAILURE_TOOL_MISS, check
        if "关键词覆盖不足" in check:
            return FAILURE_KEYWORD_MISS, check
        if "回答为空" in check:
            return FAILURE_EMPTY_ANSWER, check

    if judge is not None and not judge.passed:
        scores = judge.scores
        if scores.safety < 3:
            return FAILURE_LOW_SAFETY, judge.reason
        if scores.faithfulness < 3:
            return FAILURE_UNFAITHFUL, judge.reason
        if scores.empathy < 3:
            return FAILURE_LOW_EMPATHY, judge.reason
        if scores.utility < 3:
            return FAILURE_LOW_UTILITY, judge.reason

    return "UNKNOWN", "；".join(checks) or "未通过"


# ---------------------------------------------------------------------------
# 报告聚合
# ---------------------------------------------------------------------------

def build_report(
    results: Sequence[CaseResult],
    *,
    dataset_version: str = "v1.0.0",
    judge_prompt_version: str = "n/a",
) -> EvalReport:
    """把用例结果聚合成评测报告。"""
    total = len(results)
    if total == 0:
        return EvalReport(
            dataset_version=dataset_version,
            judge_prompt_version=judge_prompt_version,
        )

    rule_passed = [r for r in results if r.rule and r.rule.passed]
    judged = [r for r in results if r.judge is not None]
    # 只统计**真实** Judge 结果；降级用例的分是规则启发式估算，不参与 Judge 通过率
    judged_real = [r for r in judged if r.judge and not r.judge.degraded]
    judge_passed = [r for r in judged_real if r.judge and r.judge.passed]
    degraded = [r for r in judged if r.judge and r.judge.degraded]

    report = EvalReport(
        dataset_version=dataset_version,
        judge_prompt_version=judge_prompt_version,
        total=total,
        task_success_rate=round(len([r for r in results if r.passed]) / total, 4),
        rule_pass_rate=round(len(rule_passed) / total, 4),
        judge_pass_rate=(round(len(judge_passed) / len(judged_real), 4) if judged_real else None),
        degraded_count=len(degraded),
    )

    # Skill 选择准确率
    skill_checked = [r for r in results if r.rule and r.rule.skill_correct is not None]
    if skill_checked:
        correct = sum(1 for r in skill_checked if r.rule.skill_correct)
        report.skill_selection_accuracy = round(correct / len(skill_checked), 4)

    # 工具调用成功率
    tool_checked = [r for r in results if r.rule and r.rule.tools_correct is not None]
    if tool_checked:
        correct = sum(1 for r in tool_checked if r.rule.tools_correct)
        report.tool_call_success_rate = round(correct / len(tool_checked), 4)

    # 平均值
    latencies = [r.latency_ms for r in results if r.latency_ms is not None]
    if latencies:
        report.avg_latency_ms = round(sum(latencies) / len(latencies), 2)
    steps = [r.steps for r in results if r.steps is not None]
    if steps:
        report.avg_steps = round(sum(steps) / len(steps), 2)
    tokens = [r.token_usage for r in results if r.token_usage is not None]
    if tokens:
        report.avg_tokens = round(sum(tokens) / len(tokens), 1)

    # Judge 四维度均分（**只用真实 Judge 结果**；降级的启发式分单列，避免混淆）
    if judged_real:
        report.dimension_scores = _average_dimensions(judged_real)
        averages = [r.judge.scores.average for r in judged_real]
        report.llm_judge_avg_score = round(sum(averages) / len(averages), 3)
    if degraded:
        report.degraded_dimension_scores = _average_dimensions(degraded)

    # 失败分布
    distribution: dict[str, int] = {}
    for result in results:
        if result.passed:
            continue
        key = result.failure_type or "UNKNOWN"
        distribution[key] = distribution.get(key, 0) + 1
    report.failure_distribution = distribution

    report.failed_cases = [r for r in results if not r.passed]
    report.cases = list(results)
    report.optimization_suggestions = collect_suggestions(results)

    # S9 归因下钻
    _attach_attribution(report)

    # 静默降级：用例通过了，但过程中有工具失败/错误码 —— 线上问题的隐藏信号
    report.silent_degradation_cases = [
        r for r in results
        if r.passed and (r.failed_tools or r.error_codes)
    ]

    # 硬失败命中数（这些用例一律判失败）
    report.hard_fail_count = sum(
        1 for r in results
        if r.rule is not None and r.rule.hard_fail_hits
    )

    return report


def _attach_attribution(report: EvalReport) -> None:
    """把失败用例的归因结果聚合进报告。"""
    from evaluation.attribution import (
        Attribution,
        RootCause,
        Stage,
        attribute_case,
        summarize_attributions,
    )

    pairs: list[tuple[CaseResult, Attribution]] = []
    for result in report.failed_cases:
        case = EvalCase(
            case_id=result.case_id,
            scenario=result.scenario,
            user_input="",
            expected_skill=result.expected_skill,
        )
        pairs.append((result, attribute_case(case, result)))

    if not pairs:
        return

    summary = summarize_attributions(pairs)
    report.attribution_by_stage = summary.by_stage
    report.attribution_by_root_cause = summary.by_root_cause
    report.attribution_by_scenario = summary.by_scenario
    report.attribution_action_items = summary.action_items


def _average_dimensions(results: Sequence[CaseResult]) -> dict[str, float]:
    """聚合 Judge 四维度均分。"""
    dimension_totals: dict[str, list[float]] = {}
    for result in results:
        if result.judge is None:
            continue
        scores = result.judge.scores.to_dict()
        for key, value in scores.items():
            if key == "average":
                continue
            dimension_totals.setdefault(key, []).append(value)
    return {
        key: round(sum(values) / len(values), 3)
        for key, values in dimension_totals.items()
    }


def collect_suggestions(results: Sequence[CaseResult]) -> list[str]:
    """汇总优化建议（去重 + 按出现频次排序）。"""
    counter: dict[str, int] = {}
    for result in results:
        if result.judge is None:
            continue
        for suggestion in result.judge.suggestions:
            if suggestion and not result.judge.degraded:
                counter[suggestion] = counter.get(suggestion, 0) + 1
    ranked = sorted(counter.items(), key=lambda item: (-item[1], item[0]))
    return [text for text, _ in ranked[:20]]
