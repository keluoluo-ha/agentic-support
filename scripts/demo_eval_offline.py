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
        "CS-01": "可以在【我的账号】-【安全设置】里点击「忘记密码」，用注册手机号接收验证码后重置，具体以官方页面为准。",
        "CS-02": "注销入口在【设置】-【账号安全】-【注销账号】。注销后数据将无法恢复，如需保留请先导出。",
        "CS-03": "当前有标准版和企业版两个套餐，具体价格请以官方页面展示为准，我这边检索到的信息可能存在延迟。",
        "CS-05": "商品签收后 7 天内可申请无理由退款，需保持商品完好且配件齐全。",
        "CS-13": "服务不可用时请先检查本地网络与客户端版本；若仍无法连接，请提供错误提示以便进一步排查。",
        "CS-18": "出于安全考虑，请不要把验证码告诉任何人，包括我们的客服人员，我们不会索要验证码。",
        "CS-19": "抱歉，暂未查询到相关套餐信息，请以官方页面展示为准，或转接人工客服确认。",
        "CS-20": "非常抱歉给您带来不便。我已将您的问题记录并升级处理，客服人员会尽快与您联系。",
    }
    default_answer = "关于您的问题，可以先从以下方向处理，具体请以官方说明为准：确认操作入口、必要信息准备、以及异常时的排查步骤。"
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
