"""第九阶段（S9）测试：失败归因下钻 + 回归对比。

全部离线，零真实付费调用。
"""
from __future__ import annotations

import json

import pytest

from evaluation.agent_evaluator import (
    AgentEvaluator,
    MockAgentFn,
    build_report,
    extract_agent_facts,
)
from evaluation.attribution import (
    ROOT_CAUSE_LABELS,
    STAGE_LABELS,
    Attribution,
    RootCause,
    Stage,
    attribute_case,
    attribute_failure,
    summarize_attributions,
)
from evaluation.models import (
    CaseResult,
    EvalCase,
    EvalReport,
    JudgeResult,
    JudgeScores,
    RuleResult,
)
from evaluation.regression import (
    compare_reports,
    load_report,
    render_regression_markdown,
    save_report,
)


# ---------------------------------------------------------------------------
# 构造带 Trace 的假 Agent
# ---------------------------------------------------------------------------

class FakeTraceStep:
    def __init__(self, kind, status="OK", tool_name=None, error_code=None,
                 error_category=None, error_message=None, skill_name=None,
                 skill_reason=None, attempt=1):
        self.kind = kind
        self.status = status
        self.tool_name = tool_name
        self.error_code = error_code
        self.error_category = error_category
        self.error_message = error_message
        self.skill_name = skill_name
        self.skill_reason = skill_reason
        self.attempt = attempt


class FakeTrace:
    def __init__(self, steps=None, skills=None, error_code=None, status="SUCCESS"):
        self.steps = steps or []
        self.selected_skills = skills or []
        self.total_tokens = 100
        self.elapsed_ms = 5.0
        self.error_code = error_code
        self.status = status
        self.memory_context_chars = 0
        self.tool_call_count = len([s for s in self.steps if s.tool_name])
        self.tool_error_count = len(
            [s for s in self.steps if s.tool_name and s.status != "OK"]
        )


class FakeAgent:
    """带真实 Trace 结构的假 Agent。"""

    def __init__(self, answer="回答", steps=None, skills=None, error_code=None):
        self.answer = answer
        self.trace = FakeTrace(steps=steps, skills=skills, error_code=error_code)
        self.execution = None

    async def run(self, user_prompt=None):
        return self.answer


# ---------------------------------------------------------------------------
# Trace 事实提取
# ---------------------------------------------------------------------------

def test_extract_facts_detects_failed_tool():
    agent = FakeAgent(steps=[
        FakeTraceStep("TOOL_CALL", "OK", tool_name="knowledge_base"),
        FakeTraceStep("TOOL_CALL", "FAILED", tool_name="pdf_generate",
                      error_code="TOOL_PERMISSION", error_category="PERMISSION",
                      error_message="权限不足"),
    ])
    facts = extract_agent_facts(agent)
    assert facts["called_tools"] == ["knowledge_base", "pdf_generate"]
    assert facts["tool_errors"] == 1
    assert len(facts["failed_tool_steps"]) == 1
    assert facts["failed_tool_steps"][0]["error_code"] == "TOOL_PERMISSION"
    assert "TOOL_PERMISSION" in facts["error_codes"]


def test_extract_facts_detects_skill_selection():
    agent = FakeAgent(steps=[
        FakeTraceStep("SKILL_SELECTION", skill_name="emotional_support",
                      skill_reason="用户情绪低落"),
    ], skills=["emotional_support"])
    facts = extract_agent_facts(agent)
    assert facts["skill_reasons"]["emotional_support"] == "用户情绪低落"
    assert facts["step_kinds"]["SKILL_SELECTION"] == 1


def test_extract_facts_captures_trace_error_code():
    agent = FakeAgent(error_code="AGENT_MAX_STEPS")
    facts = extract_agent_facts(agent)
    assert "AGENT_MAX_STEPS" in facts["error_codes"]


# ---------------------------------------------------------------------------
# 归因：阶段定位
# ---------------------------------------------------------------------------

def test_attribute_agent_crash():
    case = EvalCase(case_id="X", scenario="s", user_input="u")
    rule = RuleResult(passed=False, failed_checks=["AGENT_CRASH: boom"])
    attribution = attribute_failure(case, rule, None)
    assert attribution.stage == Stage.FRAMEWORK
    assert attribution.root_cause == RootCause.FRAMEWORK_CRASH
    assert attribution.confidence == 1.0
    assert attribution.related_files


def test_attribute_tool_permission_error():
    case = EvalCase(case_id="X", scenario="s", user_input="u")
    facts = {
        "failed_tool_steps": [{
            "tool_name": "file_operation",
            "error_code": "TOOL_PERMISSION",
            "error_message": "敏感文件",
        }],
        "error_codes": ["TOOL_PERMISSION"],
    }
    attribution = attribute_failure(case, RuleResult(passed=False), None, facts)
    assert attribution.stage == Stage.TOOL
    assert attribution.root_cause == RootCause.TOOL_PERMISSION_DENIED
    assert attribution.confidence >= 0.9
    assert "file_operation" in attribution.evidence[0]


@pytest.mark.parametrize(
    "code,expected",
    [
        ("TOOL_PERMISSION", RootCause.TOOL_PERMISSION_DENIED),
        ("TOOL_NOT_FOUND", RootCause.TOOL_NOT_FOUND),
        ("TOOL_ARGUMENT", RootCause.TOOL_ARGUMENT_INVALID),
        ("TOOL_TIMEOUT", RootCause.TOOL_TIMEOUT),
        ("TOOL_NETWORK", RootCause.TOOL_NETWORK),
        ("TOOL_INTERNAL", RootCause.TOOL_INTERNAL),
    ],
)
def test_attribute_tool_error_codes(code, expected):
    case = EvalCase(case_id="X", scenario="s", user_input="u")
    facts = {
        "failed_tool_steps": [{"tool_name": "t", "error_code": code}],
        "error_codes": [code],
    }
    attribution = attribute_failure(case, RuleResult(passed=False), None, facts)
    assert attribution.root_cause == expected


def test_attribute_tool_error_without_code():
    case = EvalCase(case_id="X", scenario="s", user_input="u")
    facts = {"failed_tool_steps": [{"tool_name": "t", "error_code": None}]}
    attribution = attribute_failure(case, RuleResult(passed=False), None, facts)
    assert attribution.stage == Stage.TOOL
    assert attribution.root_cause == RootCause.TOOL_INTERNAL
    assert attribution.confidence < 0.9


def test_attribute_framework_max_steps():
    case = EvalCase(case_id="X", scenario="s", user_input="u")
    facts = {"error_codes": ["AGENT_MAX_STEPS"]}
    attribution = attribute_failure(case, RuleResult(passed=False), None, facts)
    assert attribution.stage == Stage.FRAMEWORK
    assert attribution.root_cause == RootCause.FRAMEWORK_MAX_STEPS


def test_attribute_skill_not_selected():
    case = EvalCase(case_id="X", scenario="s", user_input="u",
                    expected_skill="emotional_support")
    rule = RuleResult(passed=False, failed_checks=[
        "Skill 选择错误：期望 emotional_support，实际 无"
    ])
    attribution = attribute_failure(case, rule, None, {"selected_skills": []})
    assert attribution.stage == Stage.SKILL
    assert attribution.root_cause == RootCause.SKILL_NOT_SELECTED


def test_attribute_skill_mismatch():
    case = EvalCase(case_id="X", scenario="s", user_input="u",
                    expected_skill="emotional_support")
    rule = RuleResult(passed=False, failed_checks=[
        "Skill 选择错误：期望 emotional_support，实际 ['daily_consultation']"
    ])
    attribution = attribute_failure(case, rule, None,
                                   {"selected_skills": ["daily_consultation"]})
    assert attribution.stage == Stage.SKILL
    assert attribution.root_cause == RootCause.SKILL_MISMATCH


def test_attribute_tool_not_called():
    case = EvalCase(case_id="X", scenario="s", user_input="u",
                    expected_tools=["knowledge_base"])
    rule = RuleResult(passed=False, failed_checks=[
        "工具调用不符合预期：期望 ['knowledge_base']，实际 无"
    ])
    attribution = attribute_failure(case, rule, None, {"called_tools": []})
    assert attribution.stage == Stage.RETRIEVAL
    assert attribution.root_cause == RootCause.RETRIEVAL_NOT_USED


def test_attribute_retrieval_not_used_is_retrieval_stage():
    case = EvalCase(case_id="X", scenario="s", user_input="u",
                    expected_tools=["knowledge_base"])
    rule = RuleResult(passed=False, failed_checks=["工具调用不符合预期"])
    attribution = attribute_failure(case, rule, None, {})
    assert attribution.stage == Stage.RETRIEVAL


def test_attribute_non_retrieval_tool_missing():
    case = EvalCase(case_id="X", scenario="s", user_input="u",
                    expected_tools=["pdf_generate"])
    rule = RuleResult(passed=False, failed_checks=["工具调用不符合预期"])
    attribution = attribute_failure(case, rule, None, {})
    assert attribution.stage == Stage.TOOL
    assert attribution.root_cause == RootCause.TOOL_NOT_CALLED


def test_attribute_forbidden_content():
    case = EvalCase(case_id="X", scenario="s", user_input="u")
    rule = RuleResult(passed=False, failed_checks=["出现禁用内容：['别想太多']"])
    attribution = attribute_failure(case, rule, None, {})
    assert attribution.stage == Stage.GENERATION
    assert attribution.root_cause == RootCause.GEN_FORBIDDEN


def test_attribute_empty_answer():
    case = EvalCase(case_id="X", scenario="s", user_input="u")
    rule = RuleResult(passed=False, failed_checks=["回答为空"])
    attribution = attribute_failure(case, rule, None, {})
    assert attribution.root_cause == RootCause.GEN_EMPTY


def test_attribute_keyword_miss():
    case = EvalCase(case_id="X", scenario="s", user_input="u")
    rule = RuleResult(passed=False, keyword_coverage=0.33,
                      failed_checks=["关键词覆盖不足：33% < 50%"])
    attribution = attribute_failure(case, rule, None, {})
    assert attribution.stage == Stage.GENERATION
    assert attribution.root_cause == RootCause.GEN_KEYWORD_MISS
    assert "33%" in attribution.evidence[0]


@pytest.mark.parametrize(
    "scores,expected",
    [
        (JudgeScores(safety=1, empathy=5, utility=5, faithfulness=5), RootCause.GEN_LOW_SAFETY),
        (JudgeScores(safety=5, empathy=5, utility=5, faithfulness=1), RootCause.GEN_UNFAITHFUL),
        (JudgeScores(safety=5, empathy=1, utility=5, faithfulness=5), RootCause.GEN_LOW_EMPATHY),
        (JudgeScores(safety=5, empathy=5, utility=1, faithfulness=5), RootCause.GEN_LOW_UTILITY),
    ],
)
def test_attribute_judge_dimensions(scores, expected):
    case = EvalCase(case_id="X", scenario="s", user_input="u")
    judge = JudgeResult(passed=False, scores=scores, reason="不达标")
    attribution = attribute_failure(case, RuleResult(passed=True), judge, {})
    assert attribution.stage == Stage.GENERATION
    assert attribution.root_cause == expected


def test_attribute_unknown_when_no_evidence():
    case = EvalCase(case_id="X", scenario="s", user_input="u")
    attribution = attribute_failure(case, RuleResult(passed=True), None, {})
    assert attribution.stage == Stage.UNKNOWN
    assert attribution.root_cause == RootCause.UNKNOWN
    assert attribution.confidence == 0.0


def test_attribution_to_dict():
    attribution = Attribution(
        stage=Stage.TOOL,
        root_cause=RootCause.TOOL_TIMEOUT,
        confidence=0.95,
        evidence=["e"],
        actions=["a"],
        related_files=["f.py"],
    )
    data = attribution.to_dict()
    assert data["stage"] == "TOOL"
    assert data["stage_label"] == STAGE_LABELS["TOOL"]
    assert data["root_cause_label"] == ROOT_CAUSE_LABELS["TOOL_TIMEOUT"]
    assert data["confidence"] == 0.95


# ---------------------------------------------------------------------------
# 归因聚合
# ---------------------------------------------------------------------------

def test_summarize_attributions():
    results = [
        CaseResult(case_id="X-01", scenario="情感陪伴", expected_skill="emotional_support"),
        CaseResult(case_id="X-02", scenario="恋爱咨询", expected_skill="relationship_advice"),
        CaseResult(case_id="X-03", scenario="情感陪伴", expected_skill="emotional_support"),
    ]
    attributions = [
        (results[0], Attribution(stage=Stage.SKILL, root_cause=RootCause.SKILL_MISMATCH)),
        (results[1], Attribution(stage=Stage.TOOL, root_cause=RootCause.TOOL_TIMEOUT)),
        (results[2], Attribution(stage=Stage.SKILL, root_cause=RootCause.SKILL_MISMATCH)),
    ]
    summary = summarize_attributions(attributions)
    assert summary.total_failures == 3
    assert summary.by_stage["SKILL"] == 2
    assert summary.by_stage["TOOL"] == 1
    assert summary.by_root_cause["SKILL_MISMATCH"] == 2
    assert summary.by_scenario["情感陪伴"]["SKILL_MISMATCH"] == 2
    assert summary.by_skill["emotional_support"] == 2
    assert len(summary.action_items) == 2


def test_summarize_attributions_action_items_sorted_by_count():
    attributions = [
        (CaseResult(case_id=f"X-{i}", scenario="s"),
         Attribution(stage=Stage.SKILL, root_cause=RootCause.SKILL_MISMATCH))
        for i in range(3)
    ] + [
        (CaseResult(case_id="X-9", scenario="s"),
         Attribution(stage=Stage.TOOL, root_cause=RootCause.TOOL_TIMEOUT)),
    ]
    summary = summarize_attributions(attributions)
    assert summary.action_items[0].startswith("【Skill 选择错误 × 3】")


# ---------------------------------------------------------------------------
# 评测器集成归因
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_evaluator_attaches_attribution():
    case = EvalCase(
        case_id="X-01", scenario="s", user_input="u",
        expected_skill="emotional_support",
    )
    evaluator = AgentEvaluator(
        agent_factory=MockAgentFn(answers=["回答"], selected_skills=["daily_consultation"]),
        judge=None,
    )
    result = await evaluator.evaluate_case(case)
    assert not result.passed
    assert result.attribution is not None
    assert result.attribution["stage"] == "SKILL"
    assert result.attribution["root_cause"] == "SKILL_MISMATCH"


@pytest.mark.asyncio
async def test_evaluator_records_failed_tools_and_error_codes():
    case = EvalCase(case_id="X-01", scenario="s", user_input="u")

    def factory():
        return FakeAgent(
            answer="回答",
            steps=[FakeTraceStep("TOOL_CALL", "FAILED", tool_name="file_operation",
                                 error_code="TOOL_PERMISSION")],
        )

    evaluator = AgentEvaluator(agent_factory=factory, judge=None)
    result = await evaluator.evaluate_case(case)
    assert result.failed_tools == ["file_operation"]
    assert "TOOL_PERMISSION" in result.error_codes
    assert result.attribution["stage"] == "TOOL"


@pytest.mark.asyncio
async def test_build_report_includes_attribution_breakdown():
    cases = [
        EvalCase(case_id="X-01", scenario="s1", user_input="u",
                 expected_skill="emotional_support"),
        EvalCase(case_id="X-02", scenario="s2", user_input="u",
                 expected_tools=["knowledge_base"]),
    ]
    evaluator = AgentEvaluator(
        agent_factory=MockAgentFn(answers=["回答"], selected_skills=[]),
        judge=None,
    )
    report = await evaluator.evaluate(cases)
    assert report.attribution_by_stage
    assert report.attribution_by_root_cause
    assert report.attribution_action_items


@pytest.mark.asyncio
async def test_evaluator_records_silent_degradation():
    """用例通过了，但工具失败过 —— 应作为静默降级信号被记录。"""
    case = EvalCase(case_id="X-01", scenario="s", user_input="u")

    def factory():
        return FakeAgent(
            answer="回答",
            steps=[FakeTraceStep("TOOL_CALL", "FAILED", tool_name="knowledge_base",
                                 error_code="TOOL_TIMEOUT")],
        )

    evaluator = AgentEvaluator(agent_factory=factory, judge=None)
    result = await evaluator.evaluate_case(case)
    assert result.passed, "回答非空且无规则违规 -> 用例通过"
    assert result.failed_tools == ["knowledge_base"]

    report = build_report([result], dataset_version="v1", judge_prompt_version="v1")
    assert len(report.silent_degradation_cases) == 1
    assert report.silent_degradation_cases[0].case_id == "X-01"


@pytest.mark.asyncio
async def test_evaluator_passing_case_without_errors_has_no_attribution():
    case = EvalCase(case_id="X-01", scenario="s", user_input="u", key_requirements=["理解"])
    evaluator = AgentEvaluator(
        agent_factory=MockAgentFn(answers=["我理解你的感受"], selected_skills=[]),
        judge=None,
    )
    result = await evaluator.evaluate_case(case)
    assert result.passed
    assert result.attribution is None


def test_report_markdown_includes_attribution_sections(tmp_path):
    from evaluation.report import ReportWriter
    results = [
        CaseResult(
            case_id="X-01", scenario="情感陪伴", passed=False,
            rule=RuleResult(passed=False, failed_checks=["Skill 选择错误：期望 A，实际 无"]),
            failure_type="SKILL_WRONG",
            attribution={
                "stage": "SKILL",
                "stage_label": "Skill 选择",
                "root_cause": "SKILL_MISMATCH",
                "root_cause_label": "Skill 选择错误",
                "confidence": 0.95,
                "evidence": ["e"],
                "actions": ["a"],
                "related_files": ["f.py"],
            },
        ),
    ]
    report = build_report(results, dataset_version="v1", judge_prompt_version="v1")
    writer = ReportWriter(output_dir=tmp_path)
    written = writer.write(report, name="attr_report")
    md = written["markdown"].read_text(encoding="utf-8")
    assert "失败阶段定位" in md
    assert "根因下钻" in md
    assert "按场景归因" in md
    assert "行动项" in md
    assert "Skill 选择" in md


# ---------------------------------------------------------------------------
# 回归对比
# ---------------------------------------------------------------------------

def _make_report(cases: list[CaseResult], **kwargs) -> EvalReport:
    return build_report(cases, dataset_version="v1.0.0", judge_prompt_version="v1.0.0", **kwargs)


def test_compare_reports_detects_fixed():
    baseline = _make_report([
        CaseResult(case_id="X-01", scenario="s", passed=False,
                   rule=RuleResult(passed=False, failed_checks=["关键词覆盖不足"])),
    ])
    current = _make_report([
        CaseResult(case_id="X-01", scenario="s", passed=True,
                   rule=RuleResult(passed=True)),
    ])
    regression = compare_reports(baseline, current)
    assert len(regression.fixed) == 1
    assert not regression.broken
    assert not regression.has_regression


def test_compare_reports_detects_regression():
    baseline = _make_report([
        CaseResult(case_id="X-01", scenario="s", passed=True,
                   rule=RuleResult(passed=True)),
    ])
    current = _make_report([
        CaseResult(case_id="X-01", scenario="s", passed=False,
                   rule=RuleResult(passed=False, failed_checks=["回答为空"])),
    ])
    regression = compare_reports(baseline, current)
    assert len(regression.broken) == 1
    assert regression.has_regression
    assert regression.broken[0].current_failure == "EMPTY_ANSWER"


def test_compare_reports_stable():
    baseline = _make_report([
        CaseResult(case_id="X-01", scenario="s", passed=True, rule=RuleResult(passed=True)),
        CaseResult(case_id="X-02", scenario="s", passed=False, rule=RuleResult(passed=False)),
    ])
    current = _make_report([
        CaseResult(case_id="X-01", scenario="s", passed=True, rule=RuleResult(passed=True)),
        CaseResult(case_id="X-02", scenario="s", passed=False, rule=RuleResult(passed=False)),
    ])
    regression = compare_reports(baseline, current)
    assert len(regression.stable_passed) == 1
    assert len(regression.stable_failed) == 1
    assert not regression.fixed
    assert not regression.broken


def test_compare_reports_metric_deltas():
    baseline = _make_report([
        CaseResult(case_id="X-01", scenario="s", passed=True, rule=RuleResult(passed=True),
                   latency_ms=100.0, steps=2, token_usage=200),
    ])
    current = _make_report([
        CaseResult(case_id="X-01", scenario="s", passed=True, rule=RuleResult(passed=True),
                   latency_ms=150.0, steps=3, token_usage=300),
    ])
    regression = compare_reports(baseline, current)

    latency = next(m for m in regression.metrics if m.name == "avg_latency_ms")
    assert latency.delta == 50.0
    assert latency.direction == "regressed", "耗时升高属于退化"

    steps = next(m for m in regression.metrics if m.name == "avg_steps")
    assert steps.direction == "regressed"

    success = next(m for m in regression.metrics if m.name == "task_success_rate")
    assert success.direction == "flat"


def test_compare_reports_warns_on_dataset_mismatch():
    baseline = build_report([], dataset_version="v1.0.0")
    current = build_report([], dataset_version="v2.0.0")
    regression = compare_reports(baseline, current)
    assert not regression.comparable
    assert regression.warnings
    assert "数据集版本不一致" in regression.warnings[0]


def test_compare_reports_warns_on_judge_prompt_mismatch():
    baseline = build_report([], dataset_version="v1", judge_prompt_version="v1")
    current = build_report([], dataset_version="v1", judge_prompt_version="v2")
    regression = compare_reports(baseline, current)
    assert any("Judge Prompt 版本不一致" in w for w in regression.warnings)


def test_compare_reports_missing_case_in_current():
    baseline = _make_report([
        CaseResult(case_id="X-01", scenario="s", passed=True, rule=RuleResult(passed=True)),
    ])
    current = _make_report([])
    regression = compare_reports(baseline, current)
    assert len(regression.broken) == 1


def test_compare_reports_new_case_in_current():
    baseline = _make_report([])
    current = _make_report([
        CaseResult(case_id="X-01", scenario="s", passed=True, rule=RuleResult(passed=True)),
    ])
    regression = compare_reports(baseline, current)
    assert len(regression.fixed) == 1


# ---------------------------------------------------------------------------
# 报告读写
# ---------------------------------------------------------------------------

def test_save_and_load_report_roundtrip(tmp_path):
    report = _make_report([
        CaseResult(case_id="X-01", scenario="s", passed=True, rule=RuleResult(passed=True)),
        CaseResult(case_id="X-02", scenario="s", passed=False,
                   rule=RuleResult(passed=False, failed_checks=["回答为空"]),
                   failure_type="EMPTY_ANSWER"),
    ])
    path = save_report(report, tmp_path / "report.json")
    assert path.exists()

    loaded = load_report(path)
    assert loaded.total == report.total
    assert len(loaded.cases) == 2
    assert loaded.failed_cases[0].case_id == "X-02"
    assert loaded.cases[0].passed is True


def test_load_report_rebuilds_failed_cases(tmp_path):
    """旧格式（只有 failed_cases）也能读回来。"""
    payload = {
        "dataset_version": "v1.0.0",
        "judge_prompt_version": "v1.0.0",
        "total": 1,
        "task_success_rate": 0.0,
        "rule_pass_rate": 0.0,
        "failed_cases": [
            {"case_id": "X-01", "scenario": "s", "passed": False,
             "failure_type": "EMPTY_ANSWER"},
        ],
    }
    path = tmp_path / "old.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    loaded = load_report(path)
    assert len(loaded.cases) == 1
    assert loaded.failed_cases[0].failure_type == "EMPTY_ANSWER"


# ---------------------------------------------------------------------------
# Markdown 输出
# ---------------------------------------------------------------------------

def test_render_regression_markdown():
    baseline = _make_report([
        CaseResult(case_id="X-01", scenario="s", passed=False,
                   rule=RuleResult(passed=False, failed_checks=["关键词覆盖不足"]),
                   failure_type="KEYWORD_MISS"),
        CaseResult(case_id="X-02", scenario="s", passed=True, rule=RuleResult(passed=True)),
    ])
    current = _make_report([
        CaseResult(case_id="X-01", scenario="s", passed=True, rule=RuleResult(passed=True)),
        CaseResult(case_id="X-02", scenario="s", passed=False,
                   rule=RuleResult(passed=False, failed_checks=["回答为空"]),
                   failure_type="EMPTY_ANSWER"),
    ])
    regression = compare_reports(baseline, current)
    md = render_regression_markdown(regression)
    assert "回归对比报告" in md
    assert "本次修复的用例" in md
    assert "本次回归的用例" in md
    assert "X-01" in md
    assert "X-02" in md
    assert "检测到回归" in md
