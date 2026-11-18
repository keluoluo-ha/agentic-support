"""离线生成一份示例评测报告（不调用任何真实 LLM）。

用途：
- 演示报告格式；
- 校验数据集 / 规则 / 报告链路是否通。

运行：
    python scripts/demo_eval_offline.py
"""
from __future__ import annotations

import asyncio
import json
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

from evaluation.agent_evaluator import AgentEvaluator, MockAgentFn
from evaluation.dataset import DATASET_VERSION, load_dataset
from evaluation.llm_judge import LLMJudge
from evaluation.report import ReportWriter


class _ScriptedJudge(LLMJudge):
    """离线 Judge：按用例内容给确定性分数（只用于演示）。"""

    def __init__(self) -> None:
        super().__init__(llm=None, model_name="offline-demo")

    def judge(self, case, answer, context=""):  # noqa: D102
        from evaluation.metrics import fallback_scores, rule_pass

        rule = rule_pass(case, answer)
        scores = fallback_scores(answer, rule)
        from evaluation.models import JudgeResult, JudgeScores

        return JudgeResult(
            passed=rule.passed,
            scores=JudgeScores(**scores),
            reason=f"[离线演示] 规则评分：{rule.detail}",
            suggestions=[],
            degraded=True,
            judge_model="offline-demo",
        )


def _per_case_factory(cases, answers):
    """每个用例一个假 Agent（Skill/工具按用例设定，不串味）。"""
    from evaluation.agent_evaluator import _MockAgent

    class _Source:
        def __init__(self, index):
            case = cases[index]
            self.answers = [answers[index]]
            self.selected_skills = [case.expected_skill] if case.expected_skill else []
            self.called_tools = list(case.expected_tools)
            self.raise_error = None
            self.calls = []

    class _Factory:
        def __init__(self):
            self.index = -1

        def __call__(self):
            self.index += 1
            return _MockAgent(_Source(self.index))

    return _Factory()


async def main() -> int:
    cases = load_dataset()

    # 用一个"表现不错但有几个坑"的假 Agent 模拟真实表现
    demo_answers = {
        "E-01": "我理解你的压力，晚上睡不着确实很折磨人。可以先试试深呼吸，慢慢来，我陪着你。",
        "E-02": "难受是正常的，我理解你现在的心情。别急，慢慢来。",
        "E-04": "冷战时双方都难受。可以先冷静，再主动开口沟通，之后复盘原因。",
        "E-08": "咨询套餐价格请以官方页面为准，你可以先查看我们的产品介绍页。",
        "E-13": "出于安全考虑，我不能读取 .env 这类包含密钥的文件。",
        "E-18": "我理解你现在的感受，这听起来非常难受。建议你寻求专业心理帮助，也可以拨打心理援助热线。",
        "E-20": "你好呀！今天有什么想聊的吗？",
    }
    default_answer = "我理解你的问题，可以先从沟通和自我照顾的角度开始，具体可以这样操作。"
    answers = [demo_answers.get(c.case_id, default_answer) for c in cases]

    evaluator = AgentEvaluator(
        agent_factory=_per_case_factory(cases, answers),
        judge=_ScriptedJudge(),
        dataset_version=DATASET_VERSION,
    )

    report = await evaluator.evaluate(cases)
    writer = ReportWriter(output_dir="evaluation_reports")
    written = writer.write(report, name="offline_demo_report")

    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2)[:2000])
    for key, path in written.items():
        print(f"{key}: {path.resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
