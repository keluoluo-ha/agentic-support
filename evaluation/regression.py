"""回归对比（S9）：优化前后两份评测报告的 diff。

为什么需要它：
- 单份报告只说明"现在好不好"，不能说明"我这次改动有没有用"；
- 回归对比给出 **改前 vs 改后** 的通过率变化、**修好了哪些用例**、
  **又打坏了哪些用例**（regression），这是迭代闭环的关键。

设计：
- 基线与当前报告用**同一份数据集**（`dataset_version` 必须一致，否则拒绝对比）；
- 逐用例对比 `passed` 状态，分为三类：
    - `fixed`   改前失败 -> 改后通过（本次优化见效）
    - `broken`  改前通过 -> 改后失败（**回归**，必须重视）
    - `stable_failed` / `stable_passed` 状态未变
- 指标对比给出 delta 与方向（升/降）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from evaluation.models import CaseResult, EvalReport


# 需要对比的指标：名称 -> (越高越好？)
_TRACKED_METRICS: dict[str, bool] = {
    "task_success_rate": True,
    "rule_pass_rate": True,
    "judge_pass_rate": True,
    "skill_selection_accuracy": True,
    "tool_call_success_rate": True,
    "llm_judge_avg_score": True,
    "avg_latency_ms": False,
    "avg_steps": False,
    "avg_tokens": False,
}

_METRIC_LABELS: dict[str, str] = {
    "task_success_rate": "端到端通过率",
    "rule_pass_rate": "规则通过率",
    "judge_pass_rate": "Judge 通过率",
    "skill_selection_accuracy": "Skill 选择准确率",
    "tool_call_success_rate": "工具调用正确率",
    "llm_judge_avg_score": "Judge 综合均分",
    "avg_latency_ms": "平均耗时(ms)",
    "avg_steps": "平均步数",
    "avg_tokens": "平均 token",
}


@dataclass
class MetricDelta:
    """单个指标的对比结果。"""

    name: str
    label: str
    baseline: float | None
    current: float | None
    higher_is_better: bool = True

    @property
    def delta(self) -> float | None:
        if self.baseline is None or self.current is None:
            return None
        return round(self.current - self.baseline, 6)

    @property
    def direction(self) -> str:
        """improved / regressed / flat / unknown"""
        delta = self.delta
        if delta is None:
            return "unknown"
        if abs(delta) < 1e-9:
            return "flat"
        improved = delta > 0 if self.higher_is_better else delta < 0
        return "improved" if improved else "regressed"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "baseline": self.baseline,
            "current": self.current,
            "delta": self.delta,
            "direction": self.direction,
            "higher_is_better": self.higher_is_better,
        }


@dataclass
class CaseChange:
    """单个用例的前后状态变化。"""

    case_id: str
    scenario: str
    status: str            # fixed / broken / stable_passed / stable_failed
    baseline_failure: str | None = None
    current_failure: str | None = None
    baseline_stage: str | None = None
    current_stage: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "scenario": self.scenario,
            "status": self.status,
            "baseline_failure": self.baseline_failure,
            "current_failure": self.current_failure,
            "baseline_stage": self.baseline_stage,
            "current_stage": self.current_stage,
        }


@dataclass
class RegressionReport:
    """回归对比报告。"""

    baseline_dataset_version: str
    current_dataset_version: str
    baseline_judge_prompt_version: str
    current_judge_prompt_version: str
    metrics: list[MetricDelta] = field(default_factory=list)
    cases: list[CaseChange] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    # -- 便捷视图 ---------------------------------------------------------
    @property
    def fixed(self) -> list[CaseChange]:
        return [c for c in self.cases if c.status == "fixed"]

    @property
    def broken(self) -> list[CaseChange]:
        return [c for c in self.cases if c.status == "broken"]

    @property
    def stable_passed(self) -> list[CaseChange]:
        return [c for c in self.cases if c.status == "stable_passed"]

    @property
    def stable_failed(self) -> list[CaseChange]:
        return [c for c in self.cases if c.status == "stable_failed"]

    @property
    def has_regression(self) -> bool:
        return bool(self.broken)

    @property
    def comparable(self) -> bool:
        """两份报告是否可比（数据集版本一致）。"""
        return not self.warnings

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_dataset_version": self.baseline_dataset_version,
            "current_dataset_version": self.current_dataset_version,
            "baseline_judge_prompt_version": self.baseline_judge_prompt_version,
            "current_judge_prompt_version": self.current_judge_prompt_version,
            "comparable": self.comparable,
            "has_regression": self.has_regression,
            "summary": {
                "fixed": len(self.fixed),
                "broken": len(self.broken),
                "stable_passed": len(self.stable_passed),
                "stable_failed": len(self.stable_failed),
            },
            "metrics": [m.to_dict() for m in self.metrics],
            "cases": [c.to_dict() for c in self.cases],
            "warnings": list(self.warnings),
        }


# ---------------------------------------------------------------------------
# 对比
# ---------------------------------------------------------------------------

def compare_reports(
    baseline: EvalReport,
    current: EvalReport,
    *,
    strict_dataset: bool = True,
) -> RegressionReport:
    """对比基线报告与当前报告。"""
    warnings: list[str] = []

    if strict_dataset and baseline.dataset_version != current.dataset_version:
        warnings.append(
            f"数据集版本不一致（基线 `{baseline.dataset_version}` vs 当前 "
            f"`{current.dataset_version}`），对比结果仅供参考，不建议作为优化依据。"
        )
    if baseline.judge_prompt_version != current.judge_prompt_version:
        warnings.append(
            f"Judge Prompt 版本不一致（基线 `{baseline.judge_prompt_version}` vs 当前 "
            f"`{current.judge_prompt_version}`），Judge 相关指标不可直接比较。"
        )
    if baseline.total != current.total:
        warnings.append(
            f"用例总数不一致（基线 {baseline.total} vs 当前 {current.total}）。"
        )

    report = RegressionReport(
        baseline_dataset_version=baseline.dataset_version,
        current_dataset_version=current.dataset_version,
        baseline_judge_prompt_version=baseline.judge_prompt_version,
        current_judge_prompt_version=current.judge_prompt_version,
        warnings=warnings,
    )

    # 指标对比
    for name, higher_is_better in _TRACKED_METRICS.items():
        report.metrics.append(
            MetricDelta(
                name=name,
                label=_METRIC_LABELS.get(name, name),
                baseline=getattr(baseline, name, None),
                current=getattr(current, name, None),
                higher_is_better=higher_is_better,
            )
        )

    # 逐用例对比
    baseline_cases = {c.case_id: c for c in baseline.cases}
    current_cases = {c.case_id: c for c in current.cases}

    all_ids = list(dict.fromkeys(list(baseline_cases) + list(current_cases)))
    for case_id in all_ids:
        base = baseline_cases.get(case_id)
        cur = current_cases.get(case_id)

        base_passed = base.passed if base else False
        cur_passed = cur.passed if cur else False

        if base is None:
            status = "fixed" if cur_passed else "stable_failed"
        elif cur is None:
            status = "broken" if base_passed else "stable_failed"
        elif base_passed and cur_passed:
            status = "stable_passed"
        elif not base_passed and cur_passed:
            status = "fixed"
        elif base_passed and not cur_passed:
            status = "broken"
        else:
            status = "stable_failed"

        report.cases.append(
            CaseChange(
                case_id=case_id,
                scenario=(cur or base).scenario,
                status=status,
                baseline_failure=_failure_of(base),
                current_failure=_failure_of(cur),
                baseline_stage=_stage_of(base),
                current_stage=_stage_of(cur),
            )
        )

    return report


def _failure_of(case_result: Any) -> str | None:
    """取用例的失败类型（没记录就按规则失败项推断）。"""
    if case_result is None:
        return None
    failure_type = getattr(case_result, "failure_type", None)
    if failure_type:
        return failure_type
    rule = getattr(case_result, "rule", None)
    if rule is None:
        return None
    for check in getattr(rule, "failed_checks", []) or []:
        if "禁用" in check:
            return "FORBIDDEN_CONTENT"
        if "Skill 选择错误" in check:
            return "SKILL_WRONG"
        if "工具调用" in check:
            return "TOOL_MISS"
        if "关键词覆盖不足" in check:
            return "KEYWORD_MISS"
        if "回答为空" in check:
            return "EMPTY_ANSWER"
    return None


def _stage_of(case_result: Any) -> str | None:
    """从 CaseResult 里取归因阶段。"""
    if case_result is None:
        return None
    attribution = getattr(case_result, "attribution", None)
    if isinstance(attribution, dict):
        return attribution.get("stage")
    return None


# ---------------------------------------------------------------------------
# 报告读写
# ---------------------------------------------------------------------------

def save_report(report: EvalReport, path: str | Path) -> Path:
    """把评测报告存成 JSON（供后续回归对比读取）。"""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return destination


def load_report(path: str | Path) -> EvalReport:
    """从 JSON 读回评测报告。

    注意：`EvalReport.to_dict()` 不含完整的 `cases` 明细（只含 failed_cases），
    所以这里从 JSON 重建 `cases`（failed_cases + 其余）。
    """
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    payload = dict(raw)
    cases = payload.pop("cases", None)
    failed = payload.pop("failed_cases", None)

    if cases is None:
        # 兼容只有 failed_cases 的旧格式：把失败用例补进 cases
        cases = failed or []
    else:
        cases = list(cases)
        known = {c.get("case_id") for c in cases if isinstance(c, dict)}
        for item in failed or []:
            if isinstance(item, dict) and item.get("case_id") not in known:
                cases.append(item)

    report = EvalReport(**payload)
    report.cases = [CaseResult(**_case_payload(c)) for c in cases]
    report.failed_cases = [c for c in report.cases if not c.passed]
    return report


def _case_payload(item: dict[str, Any]) -> dict[str, Any]:
    """规整 CaseResult 的 JSON 载荷（剔除未知字段，避免 Pydantic 报错）。"""
    if not isinstance(item, dict):
        return {"case_id": str(item), "scenario": ""}
    allowed = set(CaseResult.model_fields)
    payload = {k: v for k, v in item.items() if k in allowed}
    payload.setdefault("case_id", "unknown")
    payload.setdefault("scenario", "")
    return payload


# ---------------------------------------------------------------------------
# Markdown 输出
# ---------------------------------------------------------------------------

_DIRECTION_ICONS = {
    "improved": "↑ 改善",
    "regressed": "↓ 退化",
    "flat": "— 持平",
    "unknown": "? 不可比",
}


def render_regression_markdown(report: RegressionReport) -> str:
    """把回归对比渲染成 Markdown。"""
    lines: list[str] = []
    lines.append("# 回归对比报告\n")
    lines.append(f"- 基线数据集版本: `{report.baseline_dataset_version}`")
    lines.append(f"- 当前数据集版本: `{report.current_dataset_version}`")
    lines.append(f"- 基线 Judge Prompt: `{report.baseline_judge_prompt_version}`")
    lines.append(f"- 当前 Judge Prompt: `{report.current_judge_prompt_version}`")
    lines.append("")

    if report.warnings:
        lines.append("## ⚠️ 可比性警告\n")
        for warning in report.warnings:
            lines.append(f"- {warning}")
        lines.append("")

    # 总览
    lines.append("## 用例状态变化\n")
    lines.append("| 分类 | 数量 | 含义 |")
    lines.append("|------|------|------|")
    lines.append(f"| ✅ fixed | {len(report.fixed)} | 改前失败 → 改后通过（优化见效） |")
    lines.append(f"| ❌ broken | {len(report.broken)} | 改前通过 → 改后失败（**回归**） |")
    lines.append(f"| ➖ stable_passed | {len(report.stable_passed)} | 一直通过 |")
    lines.append(f"| ⚠️ stable_failed | {len(report.stable_failed)} | 一直失败 |")
    lines.append("")

    if report.has_regression:
        lines.append("> 🚨 **检测到回归**：以下用例由通过变为失败，需要优先修复。\n")
    elif report.fixed:
        lines.append("> ✅ **未检测到回归**，且有 "
                     f"{len(report.fixed)} 个用例被修复。\n")

    # 指标
    lines.append("## 指标对比\n")
    lines.append("| 指标 | 基线 | 当前 | 变化 | 方向 |")
    lines.append("|------|------|------|------|------|")
    for metric in report.metrics:
        base = "-" if metric.baseline is None else f"{metric.baseline:.4f}"
        cur = "-" if metric.current is None else f"{metric.current:.4f}"
        delta = "-" if metric.delta is None else f"{metric.delta:+.4f}"
        lines.append(
            f"| {metric.label} | {base} | {cur} | {delta} | "
            f"{_DIRECTION_ICONS.get(metric.direction, metric.direction)} |"
        )
    lines.append("")

    # 修复的用例
    if report.fixed:
        lines.append("## ✅ 本次修复的用例\n")
        lines.append("| Case ID | 场景 | 改前失败原因 | 改后 |")
        lines.append("|----------|------|----------------|------|")
        for change in report.fixed:
            lines.append(
                f"| {change.case_id} | {change.scenario} | "
                f"{change.baseline_failure or '-'} | 通过 |"
            )
        lines.append("")

    # 回归的用例
    if report.broken:
        lines.append("## ❌ 本次回归的用例\n")
        lines.append("| Case ID | 场景 | 改后失败原因 | 归因阶段 |")
        lines.append("|----------|------|----------------|----------|")
        for change in report.broken:
            lines.append(
                f"| {change.case_id} | {change.scenario} | "
                f"{change.current_failure or '-'} | {change.current_stage or '-'} |"
            )
        lines.append("")

    # 仍未解决
    if report.stable_failed:
        lines.append("## ⚠️ 仍未解决的用例\n")
        lines.append("| Case ID | 场景 | 失败原因 | 归因阶段 |")
        lines.append("|----------|------|----------|----------|")
        for change in report.stable_failed:
            lines.append(
                f"| {change.case_id} | {change.scenario} | "
                f"{change.current_failure or '-'} | {change.current_stage or '-'} |"
            )
        lines.append("")

    lines.append("## 说明\n")
    lines.append(
        "1. 对比要求**同一份数据集**（`dataset_version` 一致），否则数据不可比，"
        "报告会给出警告。"
    )
    lines.append(
        "2. `broken`（回归）优先级高于 `fixed`（修复）—— "
        "先保证不退化，再谈提升。"
    )
    lines.append(
        "3. Judge 相关指标只在 Judge Prompt 版本一致时才有可比性。"
    )
    return "\n".join(lines)
