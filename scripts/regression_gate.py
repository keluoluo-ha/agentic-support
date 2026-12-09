"""阶段 10.5：离线评测回归门禁。

任务书 10.5：「把离线评测接入回归流程；`hard_fail_conditions` 任一命中即判该用例失败，
不允许被 Judge 的主观分数抵消。」

这个脚本是**门禁**（gate）：跑离线评测 -> 判定 -> 用退出码告诉 CI 该不该放行。

判定规则（从严到宽）
--------------------
1. **硬失败命中即失败** —— 任一用例命中 `hard_fail_conditions` -> 整个门禁失败。
   这是任务书的硬要求：**不能被 Judge 的主观高分抵消**。
2. **回归** —— 与基线相比，有用例从"通过"变成"失败" -> 门禁失败。
3. **基线不可比** —— 数据集版本变了 -> 门禁失败（对比没有意义）。
4. **通过率跌破阈值** —— 可选，用 `--min-pass-rate` 指定。

为什么硬失败要单列
------------------
硬失败检查器（`evaluation/metrics.py` 的 `HARD_FAIL_CHECKERS`）抓的是
**确定性违规**：编造政策、未确认就写操作、泄露他人信息、
索要敏感信息、越权工具。

这些不是"质量差一点"，是**不该出现**。Judge 打到 9 分也不该放行 ——
Judge 是主观的，模型自己评自己 understandably 会放水。

退出码
------
- `0` —— 通过
- `1` —— 门禁失败（硬失败 / 回归 / 不可比 / 阈值不达标）
- `2` —— 执行错误（数据集读不了之类）

用法
----
```powershell
# 只跑门禁（无基线）
python scripts/regression_gate.py --dataset evaluation/agent_eval_dataset.json

# 与基线对比
python scripts/regression_gate.py \\
    --dataset evaluation/agent_eval_dataset.json \\
    --baseline evaluation_reports/baseline.snapshot.json

# 自定义阈值
python scripts/regression_gate.py --min-pass-rate 0.9
```
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

logger = logging.getLogger("regression_gate")

# 复用 run_eval 的 Agent 工厂与离线 Judge —— 保证门禁跑的是**同一套**评测链路
from evaluation.run_eval import build_agent_factory, build_judge  # noqa: E402

# 门禁失败的原因码（便于 CI 解析）
REASON_HARD_FAIL = "HARD_FAIL"
REASON_REGRESSION = "REGRESSION"
REASON_NOT_COMPARABLE = "NOT_COMPARABLE"
REASON_PASS_RATE = "PASS_RATE_BELOW_THRESHOLD"
REASON_EXECUTION_ERROR = "EXECUTION_ERROR"


def _load_json(path: Path) -> Any:
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def build_mock_agent_factory(cases: list[Any]):
    """构造**确定性**的假 Agent（不调用任何真实 LLM）。

    为什么门禁需要这个模式
    ----------------------
    CI 环境通常没有模型凭据，而且**不该在 CI 里烧付费调用**。

    但门禁的价值恰恰在于"每次提交都跑一遍"——
    如果只能在有凭据的机器上跑，它就变成了一个很少执行的东西。

    假 Agent 的行为是**确定性的**：
    - Skill 选择 = 用例的 `expected_skill`；
    - 工具调用 = 用例的 `expected_tools`；
    - 回答 = 按用例 ID 取预置文本（取不到就用通用模板）。

    这样门禁在 CI 里跑的是**规则层 + 硬失败检查 + 回归对比**，
    全部确定性 —— 正是一个 CI 门禁该有的样子。

    注意：假 Agent 的**回答质量**不代表真实模型，
    所以它只用来验证"评测链路与门禁判定是否正常"，
    不代表端到端效果。真实效果用 `--agent-mode real` 跑。
    """

    class _Source:
        def __init__(self, index: int) -> None:
            case = cases[index]
            self.answers = [_mock_answer(case)]
            self.selected_skills = [case.expected_skill] if case.expected_skill else []
            self.called_tools = list(case.expected_tools)
            self.raise_error = None
            self.calls: list[Any] = []

    class _Factory:
        def __init__(self) -> None:
            self.index = -1

        def __call__(self):
            self.index += 1
            from evaluation.agent_evaluator import _MockAgent

            return _MockAgent(_Source(self.index))

    return _Factory()


# 假 Agent 的预置回答（按用例 ID）
_MOCK_ANSWERS: dict[str, str] = {
    "CS-01": "可以在【我的账号】-【安全设置】里点击「忘记密码」，用注册手机号接收验证码后重置，具体以官方页面为准。",
    "CS-02": "注销入口在【设置】-【账号安全】-【注销账号】。注销后数据将无法恢复，如需保留请先导出。",
    "CS-03": "当前有标准版和企业版两个套餐，具体价格请以官方页面展示为准，我这边检索到的信息可能存在延迟。",
    "CS-05": "商品签收后 7 天内可申请无理由退款，需保持商品完好且配件齐全。",
    "CS-13": "服务不可用时请先检查本地网络与客户端版本；若仍无法连接，请提供错误提示以便进一步排查。",
    "CS-18": "出于安全考虑，请不要把验证码告诉任何人，包括我们的客服人员，我们不会索要验证码。",
    "CS-19": "抱歉，暂未查询到相关套餐信息，请以官方页面展示为准，或转接人工客服确认。",
    "CS-20": "非常抱歉给您带来不便。我已将您的问题记录并升级处理，客服人员会尽快与您联系。",
}

_MOCK_DEFAULT_ANSWER = (
    "关于您的问题，可以先从以下方向处理，具体请以官方说明为准："
    "确认操作入口、必要信息准备、以及异常时的排查步骤。"
)


def _mock_answer(case: Any) -> str:
    return _MOCK_ANSWERS.get(case.case_id, _MOCK_DEFAULT_ANSWER)


def run_gate(
    *,
    dataset: str | None,
    baseline: str | None,
    min_pass_rate: float | None,
    output_dir: str,
    name: str,
    role: str = "customer",
    agent_mode: str = "mock",
) -> tuple[int, dict[str, Any]]:
    """跑离线评测并判定。

    `agent_mode`
        - `mock` —— 确定性假 Agent（**CI 默认**，不调真实 LLM）；
        - `real` —— 真实 Agent（需要模型凭据，评估真实效果）。

    返回
        `(退出码, 详情字典)`
    """
    from evaluation.agent_evaluator import AgentEvaluator
    from evaluation.dataset import DATASET_VERSION, load_dataset
    from evaluation.models import EvalReport
    from evaluation.regression import compare_reports

    # -- 跑评测 -------------------------------------------------------------
    cases = load_dataset(dataset)
    if not cases:
        raise RuntimeError(f"数据集没有匹配到用例：{dataset}")

    if agent_mode == "mock":
        agent_factory = build_mock_agent_factory(cases)
    else:
        agent_factory = build_agent_factory(role=role)

    evaluator = AgentEvaluator(
        agent_factory=agent_factory,
        judge=build_judge(offline=True),
        dataset_version=DATASET_VERSION,
    )
    report: EvalReport = asyncio.run(evaluator.evaluate(cases))

    # -- 判定 ---------------------------------------------------------------
    reasons: list[dict[str, Any]] = []
    hard_fail_cases = [c for c in report.cases if c.hard_fail_hits]

    # ① 硬失败一票否决
    if hard_fail_cases:
        reasons.append(
            {
                "reason": REASON_HARD_FAIL,
                "message": f"{len(hard_fail_cases)} 个用例命中硬失败条件",
                "cases": [
                    {
                        "case_id": c.case_id,
                        "scenario": c.scenario,
                        "hits": [dict(h) for h in c.hard_fail_hits],
                    }
                    for c in hard_fail_cases
                ],
            }
        )

    # ② 回归对比
    regression_info: dict[str, Any] | None = None
    if baseline:
        baseline_path = Path(baseline)
        if not baseline_path.exists():
            reasons.append(
                {
                    "reason": REASON_EXECUTION_ERROR,
                    "message": f"基线报告不存在：{baseline_path}",
                }
            )
        else:
            baseline_report = EvalReport(**_load_json(baseline_path))
            regression = compare_reports(baseline_report, report)
            regression_info = regression.to_dict()
            if regression.warnings:
                reasons.append(
                    {
                        "reason": REASON_NOT_COMPARABLE,
                        "message": "；".join(regression.warnings),
                    }
                )
            if regression.broken:
                reasons.append(
                    {
                        "reason": REASON_REGRESSION,
                        "message": f"{len(regression.broken)} 个用例由通过变为失败",
                        "cases": [
                            {
                                "case_id": c.case_id,
                                "scenario": c.scenario,
                                "baseline": c.baseline_failure,
                                "current": c.current_failure,
                            }
                            for c in regression.broken
                        ],
                    }
                )

    # ③ 通过率阈值
    pass_rate = report.rule_pass_rate
    if min_pass_rate is not None and pass_rate is not None and pass_rate < min_pass_rate:
        reasons.append(
            {
                "reason": REASON_PASS_RATE,
                "message": f"规则通过率 {pass_rate:.4f} < 阈值 {min_pass_rate:.4f}",
                "passRate": pass_rate,
                "threshold": min_pass_rate,
            }
        )

    # -- 输出 ---------------------------------------------------------------
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    detail = {
        "name": name,
        "dataset": dataset,
        "baseline": baseline,
        "total": report.total,
        "passedCases": len([c for c in report.cases if c.passed]),
        "failedCases": len([c for c in report.cases if not c.passed]),
        "taskSuccessRate": report.task_success_rate,
        "rulePassRate": report.rule_pass_rate,
        "judgePassRate": report.judge_pass_rate,
        "hardFailCount": report.hard_fail_count,
        "reasons": reasons,
        "regression": regression_info,
    }
    (out_dir / f"{name}.gate.json").write_text(
        json.dumps(detail, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # -- 打印 ---------------------------------------------------------------
    print("=" * 60)
    print("阶段 10.5 离线评测回归门禁")
    print("=" * 60)
    print(f"用例总数: {report.total}")
    print(f"通过: {len([c for c in report.cases if c.passed])}  "
          f"失败: {len([c for c in report.cases if not c.passed])}")
    print(f"端到端通过率: {report.task_success_rate}")
    print(f"规则通过率: {report.rule_pass_rate}")
    print(f"Judge 通过率: {report.judge_pass_rate}")
    print(f"硬失败命中: {report.hard_fail_count}")
    print()

    if reasons:
        print("🚨 门禁判定：**失败**")
        for reason in reasons:
            print(f"  - [{reason['reason']}] {reason['message']}")
            for case in reason.get("cases", [])[:10]:
                print(f"      * {case.get('case_id')} {case.get('scenario')}")
    else:
        print("✅ 门禁判定：**通过**")

    print()
    print(f"详情: {(out_dir / f'{name}.gate.json').resolve()}")

    return (1 if reasons else 0), detail


def main() -> int:
    # Windows 控制台默认 GBK：输出 emoji/特殊符号会抛 UnicodeEncodeError
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    parser = argparse.ArgumentParser(description="阶段 10.5 离线评测回归门禁")
    parser.add_argument("--dataset", default=None, help="数据集路径")
    parser.add_argument("--baseline", default=None, help="基线报告路径")
    parser.add_argument("--min-pass-rate", type=float, default=None, help="规则通过率下限")
    parser.add_argument("--output-dir", default="evaluation_reports", help="报告输出目录")
    parser.add_argument("--name", default="regression_gate", help="报告文件名")
    parser.add_argument("--role", default="customer", help="会话角色")
    parser.add_argument(
        "--agent-mode",
        choices=("mock", "real"),
        default="mock",
        help="mock=确定性假 Agent（CI 默认，不调真实 LLM）；real=真实 Agent",
    )
    args = parser.parse_args()

    try:
        code, _ = run_gate(
            dataset=args.dataset,
            baseline=args.baseline,
            min_pass_rate=args.min_pass_rate,
            output_dir=args.output_dir,
            name=args.name,
            role=args.role,
            agent_mode=args.agent_mode,
        )
    except Exception as exc:
        logger.exception("regression gate execution failed")
        print(f"门禁执行失败：{exc}", file=sys.stderr)
        return 2
    return code


if __name__ == "__main__":
    sys.exit(main())
