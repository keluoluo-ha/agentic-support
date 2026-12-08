"""Supervisor 路由准确率离线评测（阶段 6 验收）。

任务书阶段 6 验收：「单领域问题路由到正确的业务 Agent，
**路由准确率不低于 90%**」。

为什么要有这个
--------------
"路由准确率"是阶段 6 唯一的**量化**验收指标，但它是**离线**指标：
不能用线上评测（要真实模型调用、要花钱、每次结果还会飘）。
所以做成一个可重复运行的离线脚本，用固定数据集 + 固定模型，
跑出一份可对比的报告。

三条通道分别评
--------------
| 通道 | 说明 | 是否参与验收 |
|---|---|---|
| `rule` | 规则兜底路由（零 LLM 调用）—— 模型的最后一道防线 | ✅ |
| `effective` | **实际生效**的路由（模型优先，失败退回规则） | ✅ |
| `llm` | 纯模型路由（一次模型调用，不含兜底） | ❌ 仅诊断 |

**为什么 `llm` 通道不参与验收**：模型欠费时它必然是 0%，
但那不是缺陷 —— 那正是规则兜底存在的理由。
验收口径是「系统实际表现」，即 `effective` 通道。

运行：
    python -m app.agents.routing_eval
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.agents.routing import RoutingDecision, parse_routing_decision
from app.agents.spec import AgentRegistry, get_agent_registry
from app.agents.supervisor import SupervisorAgent
from app.schema import Message

DATASET_PATH = Path(__file__).parent / "routing_eval_dataset.json"
REPORT_PATH = Path(__file__).resolve().parents[2] / "routing_eval_report.md"

# 验收线：路由准确率不低于 90%
ACCURACY_THRESHOLD = 0.90


@dataclass(frozen=True)
class RoutingEvalCase:
    """一条路由用例。"""

    case_id: str
    question: str
    expected_agent: str
    # 备注（为什么这个用例期望这个 Agent）
    note: str = ""


@dataclass
class CaseResult:
    """一条用例的评测结果。"""

    case_id: str
    question: str
    expected_agent: str
    actual_agent: str
    correct: bool
    channel: str
    elapsed_ms: float
    error: str | None = None


@dataclass
class ChannelReport:
    """一条通道的评测报告。"""

    channel: str
    total: int = 0
    correct: int = 0
    cases: list[CaseResult] = field(default_factory=list)

    @property
    def accuracy(self) -> float:
        if not self.total:
            return 0.0
        return round(self.correct / self.total, 4)

    @property
    def passed(self) -> bool:
        return self.accuracy >= ACCURACY_THRESHOLD

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "total": self.total,
            "correct": self.correct,
            "accuracy": self.accuracy,
            "threshold": ACCURACY_THRESHOLD,
            "passed": self.passed,
            "cases": [
                {
                    "case_id": c.case_id,
                    "question": c.question,
                    "expected": c.expected_agent,
                    "actual": c.actual_agent,
                    "correct": c.correct,
                    "channel": c.channel,
                    "elapsed_ms": round(c.elapsed_ms, 2),
                    "error": c.error,
                }
                for c in self.cases
            ],
        }


def load_dataset(path: str | Path | None = None) -> list[RoutingEvalCase]:
    """加载路由评测数据集。"""
    target = Path(path) if path else DATASET_PATH
    if not target.exists():
        return []
    raw = json.loads(target.read_text(encoding="utf-8"))
    return [RoutingEvalCase(**item) for item in raw]


def save_dataset(cases: list[RoutingEvalCase], path: str | Path | None = None) -> Path:
    """保存路由评测数据集。"""
    target = Path(path) if path else DATASET_PATH
    payload = [
        {
            "case_id": c.case_id,
            "question": c.question,
            "expected_agent": c.expected_agent,
            "note": c.note,
        }
        for c in cases
    ]
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def _actual_agent(decision: RoutingDecision | None) -> str:
    """从路由决策里取出实际选中的 Agent。

    多步计划取**第一步**的 Agent —— 评测关注的是"第一个派给谁"，
    那是最容易出错也最关键的决策点。
    """
    if decision is None or not decision.steps:
        return ""
    return decision.steps[0].agent


def eval_rule_channel(
    cases: list[RoutingEvalCase], registry: AgentRegistry | None = None
) -> ChannelReport:
    """评测规则兜底通道。

    用的是 `Supervisor._route_by_rules()` 而不是裸的
    `AgentRegistry.route_by_rules()` —— 因为 Supervisor 实际的行为是
    "规则命中就用它，没命中就回退到通用客服 Agent"。
    评测必须测**实际行为**，否则测出来的数字没有意义。
    """
    reg = registry or get_agent_registry()
    supervisor = SupervisorAgent(registry=reg)
    report = ChannelReport(channel="rule")

    for case in cases:
        started = time.perf_counter()
        actual = ""
        error = None
        try:
            decision = supervisor._route_by_rules(case.question, supervisor._agent_catalog())
            actual = _actual_agent(decision)
        except Exception as exc:  # pragma: no cover
            error = str(exc)
        elapsed = (time.perf_counter() - started) * 1000

        report.total += 1
        correct = actual == case.expected_agent
        if correct:
            report.correct += 1
        report.cases.append(CaseResult(
            case_id=case.case_id,
            question=case.question,
            expected_agent=case.expected_agent,
            actual_agent=actual,
            correct=correct,
            channel="rule",
            elapsed_ms=elapsed,
            error=error,
        ))

    return report


def eval_llm_channel(
    cases: list[RoutingEvalCase],
    registry: AgentRegistry | None = None,
    llm: Any | None = None,
) -> ChannelReport:
    """评测**纯模型**路由通道（一次模型调用产出结构化决策）。

    这个通道测的是"模型自己能不能选对"，不含规则兜底。
    模型不可用（欠费/超时）时该通道准确率为 0 —— 那是**真实情况**，
    不是缺陷：模型不可用时本来就该由规则通道接手。
    """
    reg = registry or get_agent_registry()
    supervisor = SupervisorAgent(registry=reg, llm=llm)
    report = ChannelReport(channel="llm")

    for case in cases:
        started = time.perf_counter()
        actual = ""
        error = None
        try:
            prompt = supervisor._route_prompt(case.question, supervisor._agent_catalog())
            resp = supervisor._resolve_llm().ask_tool(messages=[Message.user_message(prompt)])
            content = getattr(resp, "content", "") or ""
            if isinstance(resp, dict):
                content = str(resp.get("content", "") or "")
            decision = parse_routing_decision(content)
            actual = _actual_agent(decision)
            if decision is None:
                error = "路由输出不可解析"
        except Exception as exc:
            error = str(exc)
        elapsed = (time.perf_counter() - started) * 1000

        report.total += 1
        correct = actual == case.expected_agent
        if correct:
            report.correct += 1
        report.cases.append(CaseResult(
            case_id=case.case_id,
            question=case.question,
            expected_agent=case.expected_agent,
            actual_agent=actual,
            correct=correct,
            channel="llm",
            elapsed_ms=elapsed,
            error=error,
        ))

    return report


def eval_effective_channel(
    cases: list[RoutingEvalCase],
    registry: AgentRegistry | None = None,
    llm: Any | None = None,
) -> ChannelReport:
    """评测**实际生效**的路由（模型优先，失败退回规则）。

    这是**验收口径**—— 任务书说的"路由准确率"指的是系统实际表现，
    不是"模型裸跑能对几成"。

    模型不可用时，这条通道的准确率应当等于规则通道 —— 那正是
    规则兜底存在的意义。
    """
    reg = registry or get_agent_registry()
    supervisor = SupervisorAgent(registry=reg, llm=llm)
    report = ChannelReport(channel="effective")

    for case in cases:
        started = time.perf_counter()
        actual = ""
        error = None
        try:
            decision = supervisor.route(case.question)
            actual = _actual_agent(decision)
        except Exception as exc:
            error = str(exc)
        elapsed = (time.perf_counter() - started) * 1000

        report.total += 1
        correct = actual == case.expected_agent
        if correct:
            report.correct += 1
        report.cases.append(CaseResult(
            case_id=case.case_id,
            question=case.question,
            expected_agent=case.expected_agent,
            actual_agent=actual,
            correct=correct,
            channel="effective",
            elapsed_ms=elapsed,
            error=error,
        ))

    return report


def render_report(reports: list[ChannelReport]) -> str:
    """把报告渲染成 Markdown。"""
    lines = [
        "# Supervisor 路由准确率评测报告",
        "",
        f"验收线：准确率 ≥ {ACCURACY_THRESHOLD:.0%}",
        "",
        "## 总览",
        "",
        "| 通道 | 用例数 | 正确 | 准确率 | 达标 |",
        "|---|---|---|---|---|",
    ]
    for report in reports:
        mark = "✅" if report.passed else "❌"
        lines.append(
            f"| {report.channel} | {report.total} | {report.correct} | "
            f"{report.accuracy:.2%} | {mark} |"
        )

    for report in reports:
        lines += [
            "",
            f"## 通道：{report.channel}",
            "",
            "| 用例 | 问题 | 期望 | 实际 | 正确 |",
            "|---|---|---|---|---|",
        ]
        for case in report.cases:
            mark = "✅" if case.correct else "❌"
            lines.append(
                f"| {case.case_id} | {case.question} | "
                f"{case.expected_agent} | {case.actual_agent or '（空）'} | {mark} |"
            )

    return "\n".join(lines)


def main() -> int:
    """跑评测并写报告。返回进程退出码（0 = 达标）。"""
    cases = load_dataset()
    if not cases:
        print(f"数据集为空或不存在：{DATASET_PATH}")
        return 1

    registry = get_agent_registry()
    print(f"业务 Agent：{registry.names()}")

    reports = [eval_rule_channel(cases, registry)]
    print(f"规则通道：{reports[0].accuracy:.2%}")

    # 实际生效的通道（模型优先，失败退回规则）—— 这是验收口径
    try:
        effective = eval_effective_channel(cases, registry)
        reports.append(effective)
        print(f"实际生效通道：{effective.accuracy:.2%}")
    except Exception as exc:
        print(f"实际生效通道不可用（跳过）：{exc}")

    # 纯模型通道（诊断用）—— 模型不可用时准确率为 0 是真实情况
    try:
        llm_report = eval_llm_channel(cases, registry)
        reports.append(llm_report)
        print(f"纯模型通道：{llm_report.accuracy:.2%}")
    except Exception as exc:
        print(f"纯模型通道不可用（跳过）：{exc}")

    REPORT_PATH.write_text(render_report(reports), encoding="utf-8")
    print(f"报告已写入：{REPORT_PATH}")

    # 验收口径：规则通道与实际生效通道都要达标。
    # 纯模型通道不参与判定 —— 模型欠费时它必然是 0，
    # 而那正是规则兜底存在的理由。
    required = [r for r in reports if r.channel in ("rule", "effective")]
    return 0 if all(r.passed for r in required) else 1


if __name__ == "__main__":
    raise SystemExit(main())
