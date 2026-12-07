"""Agent / Skill 评测模块：规则校验 + LLM-as-Judge + 归因报告。

第九阶段（任务书第九阶段）。设计原则：
- 复用现有 `app.llm.LLM`，不新增模型供应商；
- 确定性事实（工具是否调用成功、关键词是否覆盖、Skill 选对没）走**程序校验**；
- 主观质量（安全性/共情度/实用性/忠实度）才走 **LLM-as-Judge**；
- LLM 不可用（欠费/超时）时 Judge **降级为规则打分**，并在报告里标注，
  绝不伪装成真实 Judge 结果；
- 单测全部用 Mock Judge，不产生真实付费调用。

典型用法：

    from evaluation import AgentEvaluator, LLMJudge, load_dataset

    evaluator = AgentEvaluator(
        agent_factory=lambda: CustomerServiceAgent(),
        judge=LLMJudge(llm=LLM(), model_name="qwen-plus"),
    )
    report = await evaluator.evaluate(load_dataset())
"""
from evaluation.agent_evaluator import (
    AgentEvaluator,
    MockAgentFn,
    build_report,
    classify_failure,
    extract_agent_facts,
)
from evaluation.attribution import (
    ROOT_CAUSE_LABELS,
    STAGE_LABELS,
    Attribution,
    AttributionSummary,
    RootCause,
    Stage,
    attribute_case,
    attribute_failure,
    summarize_attributions,
)
from evaluation.dataset import DATASET_VERSION, load_dataset, save_dataset
from evaluation.llm_judge import (
    DIMENSION_SPEC,
    JUDGE_PROMPT_VERSION,
    LLMJudge,
    build_judge_prompt,
    parse_judge_output,
)
from evaluation.metrics import (
    fallback_scores,
    find_forbidden,
    keyword_coverage,
    rule_pass,
)
from evaluation.models import (
    CaseResult,
    EvalCase,
    EvalReport,
    JudgeResult,
    JudgeScores,
    RuleResult,
)
from evaluation.report import FAILURE_LABELS, ReportWriter
from evaluation.regression import (
    CaseChange,
    MetricDelta,
    RegressionReport,
    compare_reports,
    load_report,
    render_regression_markdown,
    save_report,
)

__all__ = [
    "AgentEvaluator",
    "MockAgentFn",
    "build_report",
    "classify_failure",
    "extract_agent_facts",
    "Attribution",
    "AttributionSummary",
    "RootCause",
    "Stage",
    "STAGE_LABELS",
    "ROOT_CAUSE_LABELS",
    "attribute_case",
    "attribute_failure",
    "summarize_attributions",
    "CaseChange",
    "MetricDelta",
    "RegressionReport",
    "compare_reports",
    "load_report",
    "save_report",
    "render_regression_markdown",
    "load_dataset",
    "save_dataset",
    "DATASET_VERSION",
    "LLMJudge",
    "JUDGE_PROMPT_VERSION",
    "DIMENSION_SPEC",
    "build_judge_prompt",
    "parse_judge_output",
    "keyword_coverage",
    "fallback_scores",
    "find_forbidden",
    "rule_pass",
    "CaseResult",
    "EvalCase",
    "EvalReport",
    "JudgeResult",
    "JudgeScores",
    "RuleResult",
    "ReportWriter",
    "FAILURE_LABELS",
]
