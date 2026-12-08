"""Multi-Agent 评测入口（阶段 9.4）。

用法：
    # 跑 Multi 模式的用例 + Single 模式对比
    python -m evaluation.run_multi_eval

    # 只跑 Multi 模式
    python -m evaluation.run_multi_eval --mode multi

    # 离线（LLM 不可用时 Judge 降级为规则打分）
    python -m evaluation.run_multi_eval --offline

产物：
    evaluation_reports/multi_eval_report.md
    evaluation_reports/multi_eval_report.json
    evaluation_reports/mode_comparison.md

阶段 9.4 验收：「评测报告能给出两种模式的对比数据」。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

from evaluation.dataset import DATASET_VERSION, load_dataset
from evaluation.llm_judge import JUDGE_PROMPT_VERSION, LLMJudge
from evaluation.models import EvalCase
from evaluation.multi_evaluator import MultiAgentEvaluator, compare_single_and_multi
from evaluation.report import ReportWriter

logger = logging.getLogger(__name__)

MULTI_DATASET_PATH = Path(__file__).parent / "multi_eval_dataset.json"


def load_multi_dataset(path: str | Path | None = None) -> list[EvalCase]:
    """加载 Multi-Agent 评测数据集。"""
    target = Path(path) if path else MULTI_DATASET_PATH
    raw = json.loads(target.read_text(encoding="utf-8"))
    return [EvalCase(**item) for item in raw]


def build_supervisor_factory(role: str = "customer"):
    """构造 Supervisor 的工厂（每次评测新建一个，避免状态串味）。"""
    from app.agents.supervisor import SupervisorAgent
    from app.agent.trace import AgentTrace

    def factory():
        supervisor = SupervisorAgent(role=role)
        # 评测也要能读 Trace —— 工具调用、错误码都从那里取
        supervisor.trace = AgentTrace(agent_name=supervisor.name)
        return supervisor

    return factory


def build_single_factory(role: str = "customer"):
    """构造 Single 模式 Agent 的工厂（对比用）。"""
    from app.agent.customer_service_agent import CustomerServiceAgent

    def factory():
        return CustomerServiceAgent(role=role)

    return factory


def build_judge(offline: bool = False) -> LLMJudge:
    """构造 Judge。offline=True 或 LLM 不可用时降级。"""
    if offline:
        return LLMJudge(llm=None, model_name="offline-rule-fallback")
    try:
        from app.config import LLM_MODEL_NAME
        from app.llm import LLM

        llm = LLM()
        return LLMJudge(llm=llm, model_name=LLM_MODEL_NAME)
    except Exception:
        logger.exception("judge llm unavailable, will degrade to rule scoring")
        return LLMJudge(llm=None, model_name="unavailable")


async def main_async(args: argparse.Namespace) -> int:
    multi_cases = load_multi_dataset(args.dataset)
    if args.case_id:
        multi_cases = [c for c in multi_cases if args.case_id in c.case_id]

    # Single 模式用同一批用例跑 —— 只有**同一批用例**才能对比
    single_cases = list(multi_cases)

    if not multi_cases:
        print("没有匹配的用例")
        return 1

    judge = build_judge(offline=args.offline)
    print(f"开始 Multi 评测：{len(multi_cases)} 个用例，Judge={judge.model_name}")
    if not judge.available:
        print("  [提示] LLM Judge 不可用，本次将降级为规则打分（报告里会标注）")

    multi_evaluator = MultiAgentEvaluator(
        supervisor_factory=build_supervisor_factory(role=args.role),
        judge=judge,
        dataset_version=DATASET_VERSION,
    )

    def on_progress(index: int, total: int, result) -> None:
        flag = "PASS" if result.passed else "FAIL"
        print(f"  [{index}/{total}] {flag} {result.case_id} {result.scenario}")

    # `evaluate()` 返回的是**报告**，逐用例结果在 `multi_evaluator.results`
    multi_report = await multi_evaluator.evaluate(
        multi_cases, on_progress=on_progress
    )
    multi_case_results = multi_evaluator.results

    single_case_results = []
    if args.mode != "multi":
        from evaluation.agent_evaluator import AgentEvaluator

        print(f"开始 Single 对照评测：{len(single_cases)} 个用例")
        single_evaluator = AgentEvaluator(
            agent_factory=build_single_factory(role=args.role),
            judge=judge,
            dataset_version=DATASET_VERSION,
        )
        await single_evaluator.evaluate(single_cases, on_progress=on_progress)
        single_case_results = single_evaluator.results

    comparison = compare_single_and_multi(single_case_results, multi_case_results)

    # 报告
    writer = ReportWriter(output_dir=args.output_dir)
    written = writer.write(multi_report, name=args.name)

    comparison_path = Path(args.output_dir) / f"{args.name}_mode_comparison.md"
    comparison_path.write_text(
        render_mode_comparison(comparison, multi_report), encoding="utf-8"
    )
    (Path(args.output_dir) / f"{args.name}_mode_comparison.json").write_text(
        json.dumps(comparison, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print()
    print("=" * 60)
    print("Multi-Agent 指标（阶段 9.4）")
    print("=" * 60)
    print(f"路由准确率:     {_fmt(multi_report.routing_accuracy)}")
    print(f"子任务成功率:   {_fmt(multi_report.subtask_success_rate)}")
    print(f"并行正确性:     {_fmt(multi_report.parallel_correctness)}")
    print(f"端到端通过率:   {multi_report.task_success_rate:.1%}")
    print(f"规则通过率:     {multi_report.rule_pass_rate:.1%}")
    print()
    print("=" * 60)
    print("Single vs Multi 对比")
    print("=" * 60)
    print(f"结论: {comparison.get('verdict', '无')}")
    for key, path in written.items():
        print(f"{key}: {path.resolve()}")
    print(f"mode comparison: {comparison_path.resolve()}")
    return 0


def render_mode_comparison(comparison: dict, multi_report) -> str:
    """把 Single vs Multi 的对比渲染成 Markdown。"""
    single = comparison.get("single", {})
    multi = comparison.get("multi", {})
    delta = comparison.get("delta", {})

    lines = [
        "# Single vs Multi 模式对比（阶段 9.4）",
        "",
        "同一批用例在两种模式下各跑一遍。",
        "只有**同一条用例**在两种模式下都跑过，才能比出代价与收益。",
        "",
        "## 指标对比",
        "",
        "| 指标 | Single | Multi | 差值 |",
        "|---|---|---|---|",
    ]

    def row(name: str, key: str, delta_key: str | None = None) -> str:
        s = single.get(key)
        m = multi.get(key)
        d = delta.get(delta_key or key)
        fmt = lambda v: "-" if v is None else f"{v}"
        return (
            f"| {name} | {fmt(s)} | {fmt(m)} | "
            f"{'-' if d is None else f'{d:+}'} |"
        )

    lines.append(row("用例数", "total"))
    lines.append(row("通过数", "passed"))
    lines.append(row("通过率", "successRate", "successRate"))
    lines.append(row("平均耗时(ms)", "avgLatencyMs", "avgLatencyMs"))
    lines.append(row("平均 token", "avgTokens", "avgTokens"))
    lines.append("")

    lines.extend([
        "## Multi 模式专属指标",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        f"| 路由准确率 | {_fmt(multi_report.routing_accuracy)} |",
        f"| 子任务成功率 | {_fmt(multi_report.subtask_success_rate)} |",
        f"| 并行正确性 | {_fmt(multi_report.parallel_correctness)} |",
        "",
        "## 结论",
        "",
        f"> {comparison.get('verdict', '无')}",
        "",
        "### 三项指标各回答什么",
        "",
        "| 指标 | 回答的问题 | 失败意味着 |",
        "|---|---|---|",
        "| 路由准确率 | 请求派给了谁？ | 派错了 Agent |",
        "| 子任务成功率 | 计划里的步骤各自做成了吗？ | 步骤失败（但整条计划可能仍成功） |",
        "| 并行正确性 | 并行该并行了吗？ | 该并行的串行了，或不该并行的并行了 |",
        "",
    ])
    return "\n".join(lines)


def _fmt(value) -> str:
    if value is None:
        return "N/A"
    try:
        return f"{float(value):.1%}"
    except (TypeError, ValueError):
        return str(value)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    parser = argparse.ArgumentParser(description="Multi-Agent 评测")
    parser.add_argument("--dataset", default=None, help="Multi 数据集路径")
    parser.add_argument("--output-dir", default="evaluation_reports", help="报告输出目录")
    parser.add_argument("--name", default="multi_eval_report", help="报告文件名")
    parser.add_argument("--case-id", default=None, help="只跑用例 ID 包含该关键字的用例")
    parser.add_argument("--role", default="customer", help="会话角色")
    parser.add_argument("--offline", action="store_true", help="离线模式")
    parser.add_argument(
        "--mode",
        choices=["single", "multi", "both"],
        default="both",
        help="跑哪个模式（both = Multi + Single 对照）",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
