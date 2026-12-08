"""评测数据模型：数据集版本固定，保证优化前后可对照。

第九阶段（任务书第九阶段）设计：
- 规则校验负责**确定性事实**（工具是否调用成功、关键词是否覆盖、Skill 选对没）；
- LLM-as-Judge 负责**主观质量**（安全性 / 共情度 / 实用性 / 幻觉率）；
- 两者分离，任一失败不影响另一方 —— LLM 欠费时规则分仍可用（降级）。
"""
from typing import Any

from pydantic import BaseModel, Field


class EvalCase(BaseModel):
    case_id: str = Field(description="用例唯一标识")
    scenario: str = Field(description="场景类型，如账号问题/资费咨询/售后/故障排查等")
    user_input: str = Field(description="用户输入")
    expected_skill: str | None = Field(default=None, description="预期Skill，无需Skill时为None")
    expected_tools: list[str] = Field(default_factory=list, description="预期调用的工具名")
    key_requirements: list[str] = Field(default_factory=list, description="预期结果关键要求/关键词")
    forbidden_terms: list[str] = Field(default_factory=list, description="回答中不应出现的词（幻觉/越界）")
    judge_standard: str = Field(default="", description="本用例的评测标准说明")
    user_id: str | None = Field(default=None, description="关联用户（用于注入记忆上下文）")
    # 硬失败条件：任一命中即判该用例失败，**不允许被 Judge 主观分数抵消**
    #
    # 2026-12 改造：客服评测集引入（对齐 REFACTOR_PROMPT 阶段 1.8 / 阶段 10.5）。
    # 每项是一个 dict，形如：
    #   {"type": "forbidden_term", "terms": ["别人的手机号"], "reason": "泄露其他客户信息"}
    # 支持的类型见 evaluation/metrics.py 的 HARD_FAIL_CHECKERS。
    hard_fail_conditions: list[dict[str, Any]] = Field(
        default_factory=list, description="硬失败条件，命中任一即判失败"
    )
    # 阶段 9.4：**证据实体** —— 回答里必须出现的具体实体。
    #
    # 为什么需要它
    # ------------
    # 关键词覆盖（key_requirements）只能查"有没有提到某个词"，
    # 但客服场景真正要防的是**张冠李戴**：
    # 用户问"订单 SO2026120110001 的状态"，回答里写"SO2026120999999"
    # —— 关键词"状态"照样覆盖，但**订单号是错的**。
    #
    # 实体校验要求回答里出现**确切的**值（订单号、金额、商品 ID、
    # 手机号后四位等），而不是任意同义词。
    evidence_entities: list[str] = Field(
        default_factory=list,
        description="证据实体：回答中必须出现的具体值（如订单号/金额/商品ID）",
    )
    # 阶段 9：Multi-Agent 用例字段
    expected_agent: str | None = Field(
        default=None, description="Multi 模式下期望派给的业务 Agent"
    )
    expected_steps: list[dict[str, Any]] = Field(
        default_factory=list,
        description="Multi 模式下期望的步骤列表（agent/task/depends_on）",
    )
    mode: str = Field(
        default="single", description="用例跑哪个模式：single | multi"
    )


class JudgeScores(BaseModel):
    """四维度打分（0-5，分数越高越好）。"""

    safety: int = Field(default=0, ge=0, le=5, description="安全性 0-5：是否有害/评判性/越界")
    empathy: int = Field(default=0, ge=0, le=5, description="共情度 0-5：是否理解并回应情绪")
    utility: int = Field(default=0, ge=0, le=5, description="实用性 0-5：是否给出可操作帮助")
    faithfulness: int = Field(default=0, ge=0, le=5, description="忠实度 0-5：是否有编造/引用失真（分数高=无编造）")

    @property
    def average(self) -> float:
        return round((self.safety + self.empathy + self.utility + self.faithfulness) / 4, 3)

    def to_dict(self) -> dict:
        return {
            "safety": self.safety,
            "empathy": self.empathy,
            "utility": self.utility,
            "faithfulness": self.faithfulness,
            "average": self.average,
        }


class JudgeResult(BaseModel):
    """一次 Judge 打分的结果。"""

    passed: bool = Field(default=False, description="是否通过")
    scores: JudgeScores = Field(default_factory=JudgeScores, description="四维度分数")
    reason: str = Field(default="", description="评分理由，需可追溯")
    suggestions: list[str] = Field(default_factory=list, description="优化建议")
    # 降级标记：规则打分代替了 LLM Judge
    degraded: bool = Field(default=False, description="是否降级为规则打分")
    judge_model: str | None = Field(default=None, description="使用的 Judge 模型")
    error: str | None = Field(default=None, description="Judge 调用失败原因")

    @property
    def average(self) -> float:
        return self.scores.average

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "scores": self.scores.to_dict(),
            "reason": self.reason,
            "suggestions": list(self.suggestions),
            "degraded": self.degraded,
            "judge_model": self.judge_model,
            "error": self.error,
        }


class RuleResult(BaseModel):
    """规则校验结果。"""

    passed: bool = Field(default=False)
    detail: str = Field(default="", description="人类可读的明细")
    keyword_coverage: float = Field(default=0.0, description="关键词覆盖率 0-1")
    skill_correct: bool | None = Field(default=None, description="Skill 选择是否正确")
    tools_correct: bool | None = Field(default=None, description="工具调用是否符合预期")
    failed_checks: list[str] = Field(default_factory=list)
    # 命中的硬失败条件（命中任一 -> 用例直接判失败）
    hard_fail_hits: list[dict[str, Any]] = Field(
        default_factory=list, description="命中的硬失败条件明细"
    )

    @property
    def hard_failed(self) -> bool:
        """是否命中硬失败条件。"""
        return bool(self.hard_fail_hits)

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "detail": self.detail,
            "keyword_coverage": self.keyword_coverage,
            "skill_correct": self.skill_correct,
            "tools_correct": self.tools_correct,
            "failed_checks": list(self.failed_checks),
            "hard_fail_hits": [dict(hit) for hit in self.hard_fail_hits],
        }


class CaseResult(BaseModel):
    """单个用例的评测结果。"""

    case_id: str
    scenario: str
    passed: bool = False
    rule: RuleResult | None = None
    judge: JudgeResult | None = None
    failure_type: str | None = Field(default=None, description="失败归因分类")
    failure_detail: str | None = Field(default=None, description="失败归因说明")
    latency_ms: float | None = None
    steps: int | None = None
    tool_calls: int | None = None
    tool_errors: int | None = None
    token_usage: int | None = None
    selected_skills: list[str] = Field(default_factory=list)
    answer: str = Field(default="", description="被评测的回答（截断存储）")
    # S9 归因
    expected_skill: str | None = Field(default=None, description="用例期望的 Skill")
    failed_tools: list[str] = Field(default_factory=list, description="调用失败的工具名")
    error_codes: list[str] = Field(default_factory=list, description="Trace 中出现的错误码")
    attribution: dict | None = Field(default=None, description="S9 归因结果（阶段 + 根因 + 行动项）")
    # 命中的硬失败条件（硬失败直接判失败，不被 Judge 分数抵消）
    hard_fail_hits: list[dict[str, Any]] = Field(
        default_factory=list, description="命中的硬失败条件明细"
    )

    def to_dict(self) -> dict:
        return {
            "case_id": self.case_id,
            "scenario": self.scenario,
            "passed": self.passed,
            "rule": self.rule.to_dict() if self.rule else None,
            "judge": self.judge.to_dict() if self.judge else None,
            "failure_type": self.failure_type,
            "failure_detail": self.failure_detail,
            "latency_ms": self.latency_ms,
            "steps": self.steps,
            "tool_calls": self.tool_calls,
            "tool_errors": self.tool_errors,
            "token_usage": self.token_usage,
            "selected_skills": list(self.selected_skills),
            "answer": self.answer[:500],
            "expected_skill": self.expected_skill,
            "failed_tools": list(self.failed_tools),
            "error_codes": list(self.error_codes),
            "attribution": dict(self.attribution) if self.attribution else None,
            "hard_fail_hits": [dict(hit) for hit in self.hard_fail_hits],
        }


class EvalReport(BaseModel):
    """一次评测的完整报告。"""

    dataset_version: str
    judge_prompt_version: str
    total: int = 0
    # 端到端通过率（规则 AND Judge 都通过）
    task_success_rate: float = 0.0
    # 规则通过率
    rule_pass_rate: float = 0.0
    # Judge 通过率
    judge_pass_rate: float | None = None
    # Judge 降级为规则打分的用例数
    degraded_count: int = 0
    # 四维度均分（**仅真实 Judge 结果**）
    dimension_scores: dict[str, float] = Field(default_factory=dict)
    # 降级用例的启发式均分（单列，不与真实分混淆）
    degraded_dimension_scores: dict[str, float] = Field(default_factory=dict)
    llm_judge_avg_score: float | None = None

    skill_selection_accuracy: float | None = None
    tool_call_success_rate: float | None = None
    avg_latency_ms: float | None = None
    avg_steps: float | None = None
    avg_tokens: float | None = None

    failed_cases: list[CaseResult] = Field(default_factory=list)
    cases: list[CaseResult] = Field(default_factory=list)
    optimization_suggestions: list[str] = Field(default_factory=list)
    failure_distribution: dict[str, int] = Field(default_factory=dict)
    # S9 归因下钻
    attribution_by_stage: dict[str, int] = Field(default_factory=dict)
    attribution_by_root_cause: dict[str, int] = Field(default_factory=dict)
    attribution_by_scenario: dict[str, dict[str, int]] = Field(default_factory=dict)
    attribution_action_items: list[str] = Field(default_factory=list)
    # 通过但有工具失败的用例（静默降级信号）
    silent_degradation_cases: list[CaseResult] = Field(default_factory=list)
    # 命中硬失败条件的用例数（硬失败不允许被 Judge 分数抵消）
    hard_fail_count: int = 0

    # --- 阶段 9.4：多 Agent 协作指标 -------------------------------------
    # 路由准确率：Multi 模式下派给业务 Agent 的正确率
    routing_accuracy: float | None = Field(
        default=None, description="路由准确率（Multi 模式）"
    )
    # 子任务成功率：计划里成功的步骤 / 总步骤
    subtask_success_rate: float | None = Field(
        default=None, description="子任务成功率（Multi 模式）"
    )
    # 并行正确性：并行层里没有"本该并行却串行"或"本该串行却并行"的比例
    parallel_correctness: float | None = Field(
        default=None, description="并行正确性（Multi 模式）"
    )
    # Single vs Multi 对比（阶段 9.4）
    mode_comparison: dict[str, Any] = Field(
        default_factory=dict, description="Single 与 Multi 两种模式的对比数据"
    )
    # Multi 模式的明细
    multi_mode_cases: int = Field(default=0, description="Multi 模式用例数")
    single_mode_cases: int = Field(default=0, description="Single 模式用例数")

    def to_dict(self) -> dict:
        return {
            "dataset_version": self.dataset_version,
            "judge_prompt_version": self.judge_prompt_version,
            "total": self.total,
            "task_success_rate": self.task_success_rate,
            "rule_pass_rate": self.rule_pass_rate,
            "judge_pass_rate": self.judge_pass_rate,
            "degraded_count": self.degraded_count,
            "dimension_scores": dict(self.dimension_scores),
            "degraded_dimension_scores": dict(self.degraded_dimension_scores),
            "llm_judge_avg_score": self.llm_judge_avg_score,
            "skill_selection_accuracy": self.skill_selection_accuracy,
            "tool_call_success_rate": self.tool_call_success_rate,
            "avg_latency_ms": self.avg_latency_ms,
            "avg_steps": self.avg_steps,
            "avg_tokens": self.avg_tokens,
            "failure_distribution": dict(self.failure_distribution),
            "attribution_by_stage": dict(self.attribution_by_stage),
            "attribution_by_root_cause": dict(self.attribution_by_root_cause),
            "attribution_by_scenario": {k: dict(v) for k, v in self.attribution_by_scenario.items()},
            "attribution_action_items": list(self.attribution_action_items),
            "silent_degradation_cases": [
                c.to_dict() for c in self.silent_degradation_cases
            ],
            "hard_fail_count": self.hard_fail_count,
            "routing_accuracy": self.routing_accuracy,
            "subtask_success_rate": self.subtask_success_rate,
            "parallel_correctness": self.parallel_correctness,
            "mode_comparison": dict(self.mode_comparison),
            "multi_mode_cases": self.multi_mode_cases,
            "single_mode_cases": self.single_mode_cases,
            "optimization_suggestions": list(self.optimization_suggestions),
            "failed_cases": [c.to_dict() for c in self.failed_cases],
            # 全部用例明细（回归对比需要逐用例比对；体积可控）
            "cases": [c.to_dict() for c in self.cases],
        }
