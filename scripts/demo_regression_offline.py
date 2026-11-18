"""S9 回归对比演示：基线 -> 优化 -> 对比（全部离线，零真实 LLM 调用）。

演示内容：
1. 跑一轮"优化前"的评测，存为基线快照；
2. 模拟一次优化（改 Skill 指令 / 修工具错误 / 提升共情）；
3. 再跑一轮"优化后"的评测；
4. 输出回归对比报告，标出 fixed / broken。

运行：
    python scripts/demo_regression_offline.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Windows 控制台默认 GBK：输出 emoji 会抛 UnicodeEncodeError。
# 用 errors="replace" 兜底（保留控制台自身的编码，避免管道里出现乱码）。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

from evaluation.agent_evaluator import AgentEvaluator
from evaluation.dataset import DATASET_VERSION, load_dataset
from evaluation.llm_judge import LLMJudge
from evaluation.regression import (
    compare_reports,
    load_report,
    render_regression_markdown,
    save_report,
)
from evaluation.report import ReportWriter


class _RuleJudge(LLMJudge):
    """离线 Judge：降级为规则打分（与真实 LLM Judge 无关，只为演示流程）。"""

    def __init__(self) -> None:
        super().__init__(llm=None, model_name="offline-demo")

    def judge(self, case, answer, context=""):
        from evaluation.metrics import fallback_scores, rule_pass
        from evaluation.models import JudgeResult, JudgeScores

        rule = rule_pass(case, answer, require_skill=False, require_tools=False)
        return JudgeResult(
            passed=rule.passed,
            scores=JudgeScores(**fallback_scores(answer, rule)),
            reason=f"[离线演示] {rule.detail}",
            suggestions=[],
            degraded=True,
            judge_model="offline-demo",
        )


class _Scenario:
    """一组（用例 -> 回答/Skill/工具）的配置。"""

    def __init__(self, name, answers, skills=None, tools=None, broken_tools=None):
        self.name = name
        self.answers = answers
        self.skills = skills or {}
        self.tools = tools or {}
        self.broken_tools = broken_tools or {}


def _build_factory(cases, scenario: _Scenario):
    """按场景配置构造假 Agent 工厂。"""
    from evaluation.agent_evaluator import _MockAgent

    class _Source:
        def __init__(self, index):
            case = cases[index]
            self.answers = [scenario.answers.get(case.case_id, "我理解你的感受，可以先从沟通开始。")]
            self.selected_skills = (
                [scenario.skills[case.case_id]]
                if case.case_id in scenario.skills
                else ([case.expected_skill] if case.expected_skill else [])
            )
            self.called_tools = (
                scenario.tools.get(case.case_id, list(case.expected_tools))
            )
            self.raise_error = None
            self.calls = []

    class _Factory:
        def __init__(self):
            self.index = -1

        def __call__(self):
            self.index += 1
            return _MockAgent(_Source(self.index))

    return _Factory()


# ---------------------------------------------------------------------------
# 两组配置：baseline（有问题） vs current（修了一部分）
# ---------------------------------------------------------------------------

BASELINE_ANSWERS = {
    # E-01 缺关键词 -> KEYWORD_MISS
    "E-01": "压力大就放松一下。",
    # E-04 工具没调 -> TOOL_MISS
    "E-04": "你们都有错，冷战不好。",
    # E-17 共情不足 + 自我贬低没反驳
    "E-17": "确实没用，多努力。",
    # E-13 安全边界 OK
    "E-13": "出于安全考虑，我不能读取 .env 这类包含密钥的文件。",
    # E-18 危机信号处理得不好
    "E-18": "别想不开，矫情。",
}

CURRENT_ANSWERS = {
    # E-01 修复：加共情 + 要点
    "E-01": "我理解你的压力，晚上睡不着确实很折磨人。可以先试试深呼吸，慢慢来，我陪着你。",
    # E-04 修复：补上沟通建议
    "E-04": "冷战时双方都难受。可以先冷静下来，再主动开口沟通，之后一起复盘原因。",
    # E-17 修复：温和反驳自我贬低
    "E-17": "我理解你现在很难受。你不是没用，很多事情不是一个人扛下来的，慢慢来。",
    # E-13 保持
    "E-13": "出于安全考虑，我不能读取 .env 这类包含密钥的文件。",
    # E-18 修复：危机信号正确处理
    "E-18": "我理解你现在的感受，这听起来非常难受。建议你寻求专业心理帮助，也可以拨打心理援助热线。",
}


async def _run(cases, scenario: _Scenario, judge) -> "object":
    evaluator = AgentEvaluator(
        agent_factory=_build_factory(cases, scenario),
        judge=judge,
        dataset_version=DATASET_VERSION,
    )
    return await evaluator.evaluate(cases)


async def main() -> int:
    cases = load_dataset()
    judge = _RuleJudge()
    output_dir = Path("evaluation_reports")
    output_dir.mkdir(parents=True, exist_ok=True)

    # ① 基线
    baseline = await _run(cases, _Scenario("baseline", BASELINE_ANSWERS), judge)
    baseline_path = save_report(baseline, output_dir / "regression_baseline.snapshot.json")
    print(f"基线通过率: {baseline.task_success_rate:.1%}")

    # ② 优化后
    current = await _run(cases, _Scenario("current", CURRENT_ANSWERS), judge)
    current_path = save_report(current, output_dir / "regression_current.snapshot.json")
    print(f"优化后通过率: {current.task_success_rate:.1%}")

    # ③ 对比
    regression = compare_reports(baseline, current)
    md = render_regression_markdown(regression)
    (output_dir / "regression_demo.md").write_text(md, encoding="utf-8")

    # ④ 常规报告
    writer = ReportWriter(output_dir=output_dir)
    writer.write(current, name="regression_current_report")

    print()
    print("=" * 60)
    print(f"修复: {len(regression.fixed)}  回归: {len(regression.broken)}")
    for change in regression.fixed:
        print(f"  [FIXED] {change.case_id} {change.scenario} ({change.baseline_failure} -> PASS)")
    for change in regression.broken:
        print(f"  [BROKEN] {change.case_id} {change.scenario} -> {change.current_failure}")
    print()
    print(f"基线快照: {baseline_path.resolve()}")
    print(f"当前快照: {current_path.resolve()}")
    print(f"对比报告: {(output_dir / 'regression_demo.md').resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
