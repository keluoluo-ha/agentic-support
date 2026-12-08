"""阶段 9 验收脚本：**不依赖 LLM** 的确定性验证。

为什么要单独写
--------------
端到端评测需要真实模型 —— 而 DashScope 账号欠费时，
所有用例都会因为"LLM 调不通"而失败，
端到端通过率**不反映实现质量**。

但阶段 9 的三项指标里，有两项本来就**不依赖 LLM**：

- **路由准确率** —— 走规则通道（`Supervisor._route_by_rules`）；
- **并行正确性** —— 纯拓扑结构，与回答内容无关。

第三项（子任务成功率）在 LLM 不可用时必然是 0 ——
子 Agent 全部失败。这时只能验证"统计口径对不对"，
不能验证"实际成功率"。

所以本脚本做三件事：
1. 用**规则通道**测路由准确率（真实的 Supervisor 行为）；
2. 用**构造好的计划**测并行正确性（真实拓扑计算）；
3. 验证子任务成功率的**统计口径**（跳过/WAITING 不算失败）。

用法：
    python scripts/verify_stage9_multi.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.agents.result import (  # noqa: E402
    AgentResult,
    AgentStatus,
    PlanState,
    PlanStep,
    PlanStepStatus,
)
from app.agents.routing import MODE_MULTI, RoutingDecision, RoutingStep  # noqa: E402
from app.agents.supervisor import SupervisorAgent  # noqa: E402
from evaluation.multi_metrics import (  # noqa: E402
    ParallelCase,
    RoutingCase,
    collect_subtasks,
    parallel_correctness,
    routing_accuracy,
)
from evaluation.multi_evaluator import _compute_layers  # noqa: E402

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    status = "OK  " if ok else "FAIL"
    print(f"  {status} {name}{('  ' + detail) if detail else ''}")
    if not ok:
        FAILURES.append(name)


# ---------------------------------------------------------------------------
# (1) 路由准确率 —— 走 Supervisor 的规则通道
# ---------------------------------------------------------------------------

ROUTING_CASES = [
    # (case_id, 问题, 期望 Agent)
    ("R-01", "我的订单到哪了？什么时候发货", "OrderFulfilmentAgent"),
    ("R-02", "订单能退吗，我要退款", "OrderFulfilmentAgent"),
    ("R-03", "帮我取消订单 SO2026120510002", "OrderFulfilmentAgent"),
    ("R-04", "我要修改手机号", "CRMAgent"),
    ("R-05", "我的会员等级是什么？有多少积分", "CRMAgent"),
    ("R-06", "星云 Pro 多少钱", "ProductAgent"),
    ("R-07", "对比一下星云 Pro 和星云 Air", "ProductAgent"),
    ("R-08", "远山充电器支持哪些协议", "ProductAgent"),
    ("R-09", "调用接口一直报 500 错误", "CustomerServiceAgent"),
    ("R-10", "套餐多少钱一个月", "CustomerServiceAgent"),
]


def verify_routing() -> None:
    print("--- (1) 路由准确率（Supervisor 规则通道）---")
    supervisor = SupervisorAgent()
    catalog = supervisor._agent_catalog()

    cases: list[RoutingCase] = []
    for case_id, question, expected in ROUTING_CASES:
        decision = supervisor._route_by_rules(question, catalog)
        actual = decision.steps[0].agent if decision.steps else ""
        cases.append(
            RoutingCase(
                case_id=case_id,
                question=question,
                expected_agent=expected,
                actual_agent=actual,
            )
        )
        mark = "OK  " if actual == expected else "FAIL"
        print(f"  {mark} {case_id} {question[:24]:26s} 期望 {expected:22s} 实际 {actual}")

    accuracy = routing_accuracy(cases)
    check("路由准确率 >= 90%", (accuracy or 0) >= 0.9, f"= {accuracy:.1%}")


# ---------------------------------------------------------------------------
# (2) 并行正确性 —— 真实拓扑计算
# ---------------------------------------------------------------------------


def build_plan(steps: list[tuple[str, str, list[str]]]) -> PlanState:
    state = PlanState(root_task_id="verify")
    for step_id, agent, deps in steps:
        state.add_step(
            PlanStep(
                step_id=step_id,
                agent_name=agent,
                task=step_id,
                depends_on=list(deps),
            )
        )
    return state


def verify_parallel() -> None:
    print()
    print("--- (2) 并行正确性（真实拓扑分层）---")

    # 场景 A：两个独立任务 -> 应该同层并行
    plan_a = build_plan([
        ("s1", "OrderFulfilmentAgent", []),
        ("s2", "ProductAgent", []),
    ])
    layers_a = _compute_layers(plan_a)
    case_a = ParallelCase(
        case_id="P-A",
        layers=layers_a,
        expected_depends_on={"s1": [], "s2": []},
        actual_depends_on={"s1": [], "s2": []},
    )
    check(
        "独立任务在同一层（并行）",
        len(layers_a) == 1 and len(layers_a[0]) == 2,
        f"layers={layers_a}",
    )
    check("场景 A 并行正确", case_a.correct)

    # 场景 B：有依赖 -> 必须分层
    plan_b = build_plan([
        ("s1", "OrderFulfilmentAgent", []),
        ("s2", "LogisticsAgent", ["s1"]),
    ])
    layers_b = _compute_layers(plan_b)
    case_b = ParallelCase(
        case_id="P-B",
        layers=layers_b,
        expected_depends_on={"s1": [], "s2": ["s1"]},
        actual_depends_on={"s1": [], "s2": ["s1"]},
    )
    check(
        "有依赖的任务分层（串行）",
        len(layers_b) == 2 and layers_b[1] == ["s2"],
        f"layers={layers_b}",
    )
    check("场景 B 并行正确", case_b.correct)

    # 场景 C：菱形依赖 -> 中间两层并行
    plan_c = build_plan([
        ("s1", "A", []),
        ("s2", "B", ["s1"]),
        ("s3", "C", ["s1"]),
        ("s4", "D", ["s2", "s3"]),
    ])
    layers_c = _compute_layers(plan_c)
    check(
        "菱形依赖：中间层两个并行",
        len(layers_c) == 3 and len(layers_c[1]) == 2,
        f"layers={layers_c}",
    )

    # 场景 D：不该并行却并行 -> 必须被抓出来
    bad = ParallelCase(
        case_id="P-D",
        layers=[["s1", "s2"]],
        expected_depends_on={"s1": [], "s2": ["s1"]},
        actual_depends_on={"s1": [], "s2": ["s1"]},
    )
    check("有依赖却并行 -> 判为不正确", not bad.correct)

    # 场景 E：该并行却串行 -> 必须被抓出来
    bad2 = ParallelCase(
        case_id="P-E",
        layers=[["s1"], ["s2"]],
        expected_depends_on={"s1": [], "s2": []},
        actual_depends_on={"s1": [], "s2": []},
    )
    check("该并行却串行 -> 判为不正确", not bad2.correct)

    total = parallel_correctness([case_a, case_b, bad, bad2])
    check("并行正确性统计可算", total is not None, f"= {total:.1%}")


# ---------------------------------------------------------------------------
# (3) 子任务成功率的统计口径
# ---------------------------------------------------------------------------


def verify_subtask_accounting() -> None:
    print()
    print("--- (3) 子任务成功率统计口径 ---")

    steps = [
        PlanStep(step_id="s1", agent_name="A", status=PlanStepStatus.DONE),
        PlanStep(step_id="s2", agent_name="B", status=PlanStepStatus.FAILED),
        PlanStep(step_id="s3", agent_name="C", status=PlanStepStatus.SKIPPED),
        PlanStep(step_id="s4", agent_name="D", status=PlanStepStatus.WAITING),
    ]
    report = collect_subtasks(steps)

    check(
        "跳过的步骤不算失败（分母只算真正执行的）",
        report.success_rate == 0.5,
        f"success_rate={report.success_rate}",
    )
    check("跳过被单独计数", report.skipped == 1)
    check("等待确认被单独计数", report.waiting == 1)
    check("失败被计数", report.failed == 1)
    check("总数正确", report.total == 4)


# ---------------------------------------------------------------------------
# (4) 依赖失败 -> 跳过（真实 Supervisor）
# ---------------------------------------------------------------------------


class ScriptedSupervisor(SupervisorAgent):
    """脚本化子 Agent 结果（不调 LLM）。"""

    def __init__(self, outcomes: dict[str, AgentResult]) -> None:
        super().__init__()
        self.outcomes = outcomes
        self.executed: list[str] = []

    async def _run_step(self, step: PlanStep) -> AgentResult:
        self.executed.append(step.step_id)
        outcome = self.outcomes.get(
            step.step_id,
            AgentResult(agent_name=step.agent_name, status=AgentStatus.SUCCESS),
        )
        step.result = outcome
        step.started_at = 1.0
        step.ended_at = 2.0
        if outcome.status == AgentStatus.WAITING:
            step.status = PlanStepStatus.WAITING
        else:
            step.status = (
                PlanStepStatus.DONE if outcome.success else PlanStepStatus.FAILED
            )
        return outcome


def make_decision(steps: list[tuple[str, str]], deps: dict[int, list[int]] | None = None) -> RoutingDecision:
    decision = RoutingDecision(mode=MODE_MULTI, channel="rule")
    deps = deps or {}
    for index, (agent, task) in enumerate(steps):
        decision.steps.append(
            RoutingStep(
                agent=agent,
                task=task,
                depends_on=list(deps.get(index, [])),
                step_id="",
            )
        )
    return decision


async def verify_skip_and_pause() -> None:
    print()
    print("--- (4) 依赖失败 -> 跳过；遇确认 -> 暂停 ---")

    # 依赖失败 -> 下游跳过且不执行
    supervisor = ScriptedSupervisor({
        "s1": AgentResult(
            agent_name="OrderFulfilmentAgent",
            status=AgentStatus.FAILED,
            error_code="AGENT_INTERNAL",
            error_message="炸了",
        ),
    })
    decision = make_decision(
        [("OrderFulfilmentAgent", "查订单"), ("CustomerServiceAgent", "后续")],
        deps={1: [1]},
    )
    await supervisor.execute_plan(decision)
    check("下游步骤被跳过", supervisor.plan.step("s2").status == PlanStepStatus.SKIPPED)
    check("被跳过的步骤不执行", "s2" not in supervisor.executed)

    # 遇确认 -> 暂停整个计划
    supervisor2 = ScriptedSupervisor({
        "s1": AgentResult(
            agent_name="OrderFulfilmentAgent",
            status=AgentStatus.WAITING,
        ),
        "s2": AgentResult(agent_name="CRMAgent", status=AgentStatus.SUCCESS),
    })
    decision2 = make_decision(
        [
            ("OrderFulfilmentAgent", "取消订单"),
            ("CRMAgent", "查会员"),
            ("ProductAgent", "查商品"),
        ],
        deps={2: [2]},
    )
    await supervisor2.execute_plan(decision2)
    check("计划进入等待态", supervisor2.plan.is_waiting)
    check("等待确认时后续层不执行", "s3" not in supervisor2.executed)


async def main() -> int:
    print("=" * 60)
    print("阶段 9 验收：多 Agent 协作（确定性验证，不依赖 LLM）")
    print("=" * 60)
    print()

    verify_routing()
    verify_parallel()
    verify_subtask_accounting()
    await verify_skip_and_pause()

    print()
    print("=" * 60)
    if FAILURES:
        print(f"RESULT: FAIL —— {len(FAILURES)} 项未通过")
        for name in FAILURES:
            print(f"  - {name}")
        return 1
    print("RESULT: PASS —— 全部通过")
    return 0


if __name__ == "__main__":
    import asyncio

    sys.exit(asyncio.run(main()))
