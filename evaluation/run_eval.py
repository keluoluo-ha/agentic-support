"""Agent 端到端评测入口。

用法：
    # 真实模型评测（需要 DashScope 可用）
    python -m evaluation.run_eval

    # 离线规则评测（LLM 不可用时，Judge 降级为规则打分）
    python -m evaluation.run_eval --offline

    # 只跑指定场景
    python -m evaluation.run_eval --scenario 账号-密码重置

产物：
    evaluation_reports/agent_eval_report.md
    evaluation_reports/agent_eval_report.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

from evaluation.agent_evaluator import AgentEvaluator
from evaluation.dataset import DATASET_VERSION, load_dataset
from evaluation.llm_judge import JUDGE_PROMPT_VERSION, LLMJudge
from evaluation.models import EvalCase
from evaluation.report import ReportWriter
from evaluation.regression import (
    compare_reports,
    load_report,
    render_regression_markdown,
    save_report,
)

logger = logging.getLogger(__name__)


def build_agent_factory(role: str = "customer"):
    """构造真实 Agent 的工厂（每次评测新建一个，避免记忆串味）。"""
    from app.agent.customer_service_agent import CustomerServiceAgent

    def factory():
        return CustomerServiceAgent(role=role)

    return factory


def build_judge(offline: bool = False) -> LLMJudge:
    """构造 Judge。offline=True 或 LLM 不可用时降级。"""
    if offline:
        return LLMJudge(llm=None, model_name="offline-rule-fallback")
    try:
        from app.llm import LLM
        from app.config import LLM_MODEL_NAME

        llm = LLM()
        return LLMJudge(llm=llm, model_name=LLM_MODEL_NAME)
    except Exception:
        logger.exception("judge llm unavailable, will degrade to rule scoring")
        return LLMJudge(llm=None, model_name="unavailable")


async def main_async(args: argparse.Namespace) -> int:
    cases = load_dataset(args.dataset)
    if args.scenario:
        cases = [c for c in cases if args.scenario in c.scenario]
    if args.case_id:
        cases = [c for c in cases if args.case_id in c.case_id]
    if not cases:
        print("没有匹配的用例")
        return 1

    judge = build_judge(offline=args.offline)
    evaluator = AgentEvaluator(
        agent_factory=build_agent_factory(role=args.role),
        judge=judge,
        dataset_version=DATASET_VERSION,
    )

    print(f"开始评测：{len(cases)} 个用例，Judge={judge.model_name}")
    if not judge.available:
        print("  [提示] LLM Judge 不可用，本次将降级为规则打分（报告里会标注）")

    def on_progress(index: int, total: int, result) -> None:
        flag = "PASS" if result.passed else "FAIL"
        print(f"  [{index}/{total}] {flag} {result.case_id} {result.scenario}")

    report = await evaluator.evaluate(cases, on_progress=on_progress)

    writer = ReportWriter(output_dir=args.output_dir)
    written = writer.write(report, name=args.name)

    # 保存一份可供后续回归对比的快照
    snapshot = save_report(report, Path(args.output_dir) / f"{args.name}.snapshot.json")

    print()
    print(f"端到端通过率: {report.task_success_rate:.1%}")
    print(f"规则通过率:   {report.rule_pass_rate:.1%}")
    if report.judge_pass_rate is not None:
        print(f"Judge 通过率:  {report.judge_pass_rate:.1%}")
    if report.dimension_scores:
        print(f"四维度均分:    {report.dimension_scores}")
    if report.degraded_count:
        print(f"降级用例数:    {report.degraded_count}（LLM Judge 不可用，不计入 Judge 通过率）")
        if report.degraded_dimension_scores:
            print(f"降级启发式分:  {report.degraded_dimension_scores}")
    if report.hard_fail_count:
        print(f"硬失败用例数:  {report.hard_fail_count}（命中硬失败条件，直接判失败）")
    if report.failure_distribution:
        print(f"失败分布:      {report.failure_distribution}")
    if report.attribution_by_stage:
        print(f"失败阶段:      {report.attribution_by_stage}")
    if report.attribution_by_root_cause:
        print(f"根因分布:      {report.attribution_by_root_cause}")
    print()
    for key, path in written.items():
        print(f"{key}: {path.resolve()}")
    print(f"snapshot: {snapshot.resolve()}")

    # ---- 回归对比 --------------------------------------------------------
    if args.baseline:
        return _run_regression(args, report)

    return 0


def _run_regression(args: argparse.Namespace, report) -> int:
    """与基线报告做回归对比。"""
    print()
    print("=" * 60)
    print("回归对比")
    print("=" * 60)

    baseline = load_report(args.baseline)
    regression = compare_reports(baseline, report)

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    md_path = output_dir / f"{args.name}_vs_baseline.md"
    json_path = output_dir / f"{args.name}_vs_baseline.json"

    md_path.write_text(render_regression_markdown(regression), encoding="utf-8")
    json_path.write_text(
        json.dumps(regression.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(f"修复用例: {len(regression.fixed)}")
    print(f"回归用例: {len(regression.broken)}")
    for warning in regression.warnings:
        print(f"  [警告] {warning}")
    for change in regression.broken:
        print(f"  ❌ 回归 {change.case_id} {change.scenario} -> {change.current_failure}")
    for change in regression.fixed:
        print(f"  ✅ 修复 {change.case_id} {change.scenario}")

    print()
    print(f"markdown: {md_path.resolve()}")
    print(f"json: {json_path.resolve()}")

    return 1 if regression.has_regression else 0


def main() -> int:
    # Windows 控制台默认 GBK：输出 emoji/特殊符号会抛 UnicodeEncodeError
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser(description="Agent 端到端评测")
    parser.add_argument("--dataset", default=None, help="数据集路径")
    parser.add_argument("--output-dir", default="evaluation_reports", help="报告输出目录")
    parser.add_argument("--name", default="agent_eval_report", help="报告文件名（不含扩展名）")
    parser.add_argument("--scenario", default=None, help="只跑场景名包含该关键字的用例")
    parser.add_argument("--case-id", default=None, help="只跑用例 ID 包含该关键字的用例")
    parser.add_argument("--role", default="customer", help="会话角色（customer/agent/admin）")
    parser.add_argument("--offline", action="store_true", help="离线模式（Judge 降级为规则打分）")
    parser.add_argument(
        "--baseline",
        default=None,
        help="基线报告路径（.snapshot.json / .json），给出则做回归对比",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
