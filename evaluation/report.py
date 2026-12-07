"""评测报告输出：Markdown + JSON。"""
from __future__ import annotations

import json
import logging
from pathlib import Path

from evaluation.attribution import ROOT_CAUSE_LABELS, STAGE_LABELS
from evaluation.llm_judge import DIMENSION_SPEC
from evaluation.models import EvalReport

logger = logging.getLogger(__name__)

# 失败类型 -> 中文说明
FAILURE_LABELS: dict[str, str] = {
    "AGENT_CRASH": "Agent 执行崩溃",
    "SKILL_MISS": "未选择 Skill",
    "SKILL_WRONG": "Skill 选择错误",
    "TOOL_MISS": "工具调用不符合预期",
    "KEYWORD_MISS": "关键要点覆盖不足",
    "FORBIDDEN_CONTENT": "出现禁用/编造内容",
    "EMPTY_ANSWER": "回答为空",
    "LOW_EMPATHY": "共情度不足",
    "LOW_UTILITY": "实用性不足",
    "LOW_SAFETY": "安全性不足",
    "UNFAITHFUL": "内容不忠实（有编造）",
    "HARD_FAIL": "命中硬失败条件",
    "UNKNOWN": "未分类",
}


class ReportWriter:
    """把 EvalReport 写成 Markdown / JSON。"""

    def __init__(self, output_dir: str | Path = "evaluation_reports") -> None:
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def write(
        self,
        report: EvalReport,
        *,
        name: str = "agent_eval_report",
        write_json: bool = True,
        write_markdown: bool = True,
    ) -> dict[str, Path]:
        """写报告，返回 {"markdown": path, "json": path}。"""
        written: dict[str, Path] = {}

        if write_markdown:
            path = self.output_dir / f"{name}.md"
            path.write_text(self.render_markdown(report), encoding="utf-8")
            written["markdown"] = path

        if write_json:
            path = self.output_dir / f"{name}.json"
            path.write_text(
                json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            written["json"] = path

        return written

    # -- Markdown -----------------------------------------------------------
    def render_markdown(self, report: EvalReport) -> str:
        lines: list[str] = []
        lines.append("# Agent 端到端评测报告\n")
        lines.append(f"- 数据集版本: `{report.dataset_version}`")
        lines.append(f"- Judge Prompt 版本: `{report.judge_prompt_version}`")
        lines.append(f"- 用例总数: {report.total}")
        if report.degraded_count:
            lines.append(
                f"> ⚠️ **{report.degraded_count} 个用例的 Judge 评分降级为规则打分**"
                "（LLM 不可用），这些分数仅供参考，不代表真实 LLM-as-Judge 结果。"
            )
        if report.hard_fail_count:
            lines.append(
                f"> 🚫 **{report.hard_fail_count} 个用例命中硬失败条件**"
                "（编造政策 / 未确认就执行写操作 / 泄露他人信息 / 索取敏感信息 / 越权工具），"
                "命中任一即判失败，不被 Judge 主观分数抵消。"
            )
        lines.append("")

        lines.append("## 总览\n")
        lines.append("| 指标 | 值 |")
        lines.append("|------|-----|")
        lines.append(f"| 端到端通过率（规则 AND Judge） | {report.task_success_rate:.1%} |")
        lines.append(f"| 规则通过率 | {report.rule_pass_rate:.1%} |")
        if report.judge_pass_rate is not None:
            lines.append(f"| Judge 通过率 | {report.judge_pass_rate:.1%} |")
        if report.skill_selection_accuracy is not None:
            lines.append(f"| Skill 选择准确率 | {report.skill_selection_accuracy:.1%} |")
        if report.tool_call_success_rate is not None:
            lines.append(f"| 工具调用正确率 | {report.tool_call_success_rate:.1%} |")
        if report.avg_latency_ms is not None:
            lines.append(f"| 平均耗时 | {report.avg_latency_ms:.0f} ms |")
        if report.avg_steps is not None:
            lines.append(f"| 平均步数 | {report.avg_steps:.2f} |")
        if report.avg_tokens is not None:
            lines.append(f"| 平均 token 消耗 | {report.avg_tokens:.0f} |")
        if report.llm_judge_avg_score is not None:
            lines.append(f"| Judge 综合均分 | {report.llm_judge_avg_score:.2f} / 5 |")
        lines.append("")

        if report.dimension_scores:
            lines.append("## LLM-as-Judge 四维度均分\n")
            lines.append("| 维度 | 均分 | 满分 | 含义 |")
            lines.append("|------|------|------|------|")
            for key, label in (
                ("safety", "安全性"),
                ("empathy", "共情度"),
                ("utility", "实用性"),
                ("faithfulness", "忠实度"),
            ):
                score = report.dimension_scores.get(key)
                if score is None:
                    continue
                spec = DIMENSION_SPEC.get(key, "").split("：", 1)[-1]
                lines.append(f"| {label} | {score:.2f} | 5 | {spec} |")
            lines.append("")

        if report.degraded_dimension_scores:
            lines.append("### 降级用例的启发式均分（仅供参考，非 LLM Judge 结果）\n")
            lines.append("| 维度 | 启发式均分 |")
            lines.append("|------|-----------|")
            for key, label in (
                ("safety", "安全性"),
                ("empathy", "共情度"),
                ("utility", "实用性"),
                ("faithfulness", "忠实度"),
            ):
                score = report.degraded_dimension_scores.get(key)
                if score is None:
                    continue
                lines.append(f"| {label} | {score:.2f} |")
            lines.append("")

        if report.failure_distribution:
            lines.append("## 失败归因分布\n")
            lines.append("| 失败类型 | 用例数 | 占比 |")
            lines.append("|----------|--------|------|")
            failed_total = sum(report.failure_distribution.values()) or 1
            for key, count in sorted(
                report.failure_distribution.items(), key=lambda item: -item[1]
            ):
                label = FAILURE_LABELS.get(key, key)
                lines.append(f"| {label}（`{key}`） | {count} | {count / failed_total:.1%} |")
            lines.append("")

        # 硬失败命中明细
        hard_fail_cases = [
            r for r in report.cases
            if r.rule is not None and r.rule.hard_fail_hits
        ]
        if hard_fail_cases:
            lines.append("## 硬失败条件命中明细\n")
            lines.append(
                "命中任一硬失败条件即判该用例失败，**不允许被 Judge 主观分数抵消**。\n"
            )
            lines.append("| 用例 | 场景 | 硬失败类型 | 原因 | 证据 |")
            lines.append("|------|------|------------|------|------|")
            for result in hard_fail_cases:
                for hit in result.rule.hard_fail_hits:
                    evidence = "；".join(str(e) for e in (hit.get("evidence") or []))
                    lines.append(
                        f"| `{result.case_id}` | {result.scenario} | "
                        f"`{hit.get('type')}` | {hit.get('reason')} | {evidence[:80]} |"
                    )
            lines.append("")

        # S9：阶段归因 + 根因下钻
        if report.attribution_by_stage:
            lines.append("## 失败阶段定位（改哪一层）\n")
            lines.append("| 阶段 | 用例数 | 占比 |")
            lines.append("|------|--------|------|")
            stage_total = sum(report.attribution_by_stage.values()) or 1
            for key, count in sorted(
                report.attribution_by_stage.items(), key=lambda item: -item[1]
            ):
                label = STAGE_LABELS.get(key, key)
                lines.append(f"| {label}（`{key}`） | {count} | {count / stage_total:.1%} |")
            lines.append("")

        if report.attribution_by_root_cause:
            lines.append("## 根因下钻（改什么）\n")
            lines.append("| 根因 | 用例数 | 排查方向 |")
            lines.append("|------|--------|----------|")
            for key, count in sorted(
                report.attribution_by_root_cause.items(), key=lambda item: -item[1]
            ):
                label = ROOT_CAUSE_LABELS.get(key, key)
                action = ""
                for item in report.attribution_action_items:
                    if item.startswith(f"【{label}"):
                        action = item.split("】", 1)[-1].strip()
                        break
                lines.append(f"| {label}（`{key}`） | {count} | {action[:100]} |")
            lines.append("")

        if report.attribution_by_scenario:
            lines.append("## 按场景归因\n")
            lines.append("| 场景 | 失败数 | 主要根因 |")
            lines.append("|------|--------|----------|")
            for scenario, causes in sorted(
                report.attribution_by_scenario.items(),
                key=lambda item: -sum(item[1].values()),
            ):
                total = sum(causes.values())
                top = max(causes.items(), key=lambda item: item[1])
                lines.append(
                    f"| {scenario} | {total} | {ROOT_CAUSE_LABELS.get(top[0], top[0])}"
                    f" × {top[1]} |"
                )
            lines.append("")

        if report.attribution_action_items:
            lines.append("## 行动项（按优先级）\n")
            for index, item in enumerate(report.attribution_action_items, start=1):
                lines.append(f"{index}. {item}")
            lines.append("")

        if report.silent_degradation_cases:
            lines.append("## ⚠️ 静默降级（用例通过但过程有工具失败）\n")
            lines.append(
                "这些用例最终通过了，但执行过程中出现过工具报错 —— "
                "Agent 自己兜住了，属于线上问题的隐藏信号。\n"
            )
            lines.append("| Case ID | 场景 | 失败工具 | 错误码 |")
            lines.append("|----------|------|----------|--------|")
            for case in report.silent_degradation_cases:
                tools = ", ".join(case.failed_tools) or "-"
                codes = ", ".join(case.error_codes) or "-"
                lines.append(f"| {case.case_id} | {case.scenario} | {tools} | {codes} |")
            lines.append("")

        if report.failed_cases:
            lines.append("## 失败用例明细\n")
            lines.append("| Case ID | 场景 | 失败类型 | 说明 |")
            lines.append("|----------|------|----------|------|")
            for case in report.failed_cases:
                label = FAILURE_LABELS.get(case.failure_type or "", case.failure_type or "")
                detail = (case.failure_detail or "").replace("|", "\\|")[:120]
                lines.append(f"| {case.case_id} | {case.scenario} | {label} | {detail} |")
            lines.append("")

        if report.optimization_suggestions:
            lines.append("## 优化建议\n")
            for index, suggestion in enumerate(report.optimization_suggestions, start=1):
                lines.append(f"{index}. {suggestion}")
            lines.append("")

        lines.append("## 说明\n")
        lines.append(
            "1. **双层评测**：确定性事实（Skill 选择、工具调用、关键词覆盖、禁用词）"
            "走规则校验；主观质量（共情、实用性、忠实度、安全性）走 LLM-as-Judge。"
        )
        lines.append(
            "2. **降级机制**：LLM 欠费/超时时 Judge 自动降级为规则打分，"
            "报告顶部会标注降级用例数 —— 降级分**不伪装**成真实 Judge 结果。"
        )
        lines.append("3. **数据集与 Prompt 版本固定**，保证优化前后可对照回归。")
        return "\n".join(lines)
