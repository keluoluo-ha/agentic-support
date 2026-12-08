"""多 Agent 协作的评测指标（阶段 9.4）。

任务书要求
----------
「评测体系增加**路由准确率**、**子任务成功率**、**并行正确性**指标，
并对比 **Single 与 Multi** 两种模式」。

三项指标各自回答什么
--------------------
| 指标 | 回答的问题 | 失败意味着 |
|---|---|---|
| **路由准确率** | 请求**派给了谁**？ | 派错了 Agent —— 用户问订单，却派给了商品 Agent |
| **子任务成功率** | 计划里的步骤**各自**做成了吗？ | 步骤失败 —— 但**整条计划**可能仍然成功（部分失败） |
| **并行正确性** | 并行**该并行**了吗？ | 该并行的串行了（慢），或不该并行的并行了（错） |

三者缺一不可
------------
只看"端到端通过率"看不出**为什么**通过：
- 路由错了但某个 Agent 恰好答得对 -> 端到端通过，路由准确率却很低；
- 全部步骤都失败但整合层糊弄出一段话 -> 端到端"看起来"正常，子任务成功率却是 0。

并行正确性尤其重要
------------------
它是**结构性**指标，不看回答内容，只看**执行拓扑**对不对：
- 用户问"订单状态和商品价格" —— 两件事互不依赖，**应该并行**；
  串行执行会让延迟翻倍。
- "先查订单号，再查这个订单的物流" —— 有依赖，**必须串行**；
  并行执行会让第二步拿不到订单号，结果必然是错的。

这个指标能抓住一类**端到端指标完全看不见**的错误：
拓扑错了，但因为两个 Agent 都恰好返回了有用信息，最终回答看着还行。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable


# ---------------------------------------------------------------------------
# 路由准确率
# ---------------------------------------------------------------------------


@dataclass
class RoutingCase:
    """一条路由评测用例。"""

    case_id: str
    question: str
    expected_agent: str | None = None
    # 期望派给哪些 Agent（任一命中即算对 —— 复合问题会派多个）
    expected_agents: list[str] = field(default_factory=list)
    actual_agent: str = ""
    actual_agents: list[str] = field(default_factory=list)

    @property
    def correct(self) -> bool:
        """路由是否正确。

        复合问题派了多个 Agent 时，**只要期望的都在里面**就算对 ——
        多派不该算错，但**少派**（期望的没派上）算错。
        """
        expected = self.expected_agents or (
            [self.expected_agent] if self.expected_agent else []
        )
        if not expected:
            # 没有期望 -> 不参与准确率统计
            return True
        actual = self.actual_agents or ([self.actual_agent] if self.actual_agent else [])
        if not actual:
            return False
        return all(agent in actual for agent in expected)


def routing_accuracy(cases: Iterable[RoutingCase]) -> float | None:
    """路由准确率。

    没有有效用例时返回 None（而不是 0.0）——
    0.0 会被误读成"一条都没派对"。
    """
    scored = [c for c in cases if (c.expected_agents or c.expected_agent)]
    if not scored:
        return None
    return sum(1 for c in scored if c.correct) / len(scored)


# ---------------------------------------------------------------------------
# 子任务成功率
# ---------------------------------------------------------------------------


@dataclass
class SubtaskOutcome:
    """一个子任务（计划步骤）的结果。"""

    step_id: str = ""
    agent_name: str = ""
    status: str = "PENDING"
    expected_agent: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status in ("DONE", "SUCCESS")

    @property
    def skipped(self) -> bool:
        return self.status == "SKIPPED"

    @property
    def agent_correct(self) -> bool:
        """派给的 Agent 是否符合预期。"""
        if not self.expected_agent:
            return True
        return self.agent_name == self.expected_agent


@dataclass
class SubtaskReport:
    """子任务成功率的统计结果。"""

    total: int = 0
    succeeded: int = 0
    failed: int = 0
    skipped: int = 0
    waiting: int = 0
    agent_mismatch: int = 0
    details: list[SubtaskOutcome] = field(default_factory=list)

    @property
    def success_rate(self) -> float | None:
        """子任务成功率。

        **分母只算"真正执行了"的步骤** —— 被跳过的步骤
        （依赖失败导致的 SKIPPED）不是子任务**失败**，
        它是上游失败的后果。把它们算进分母会把
        "上游失败导致的连锁跳过" 误报成"子任务能力不行"。

        同样地，WAITING（等用户确认）也不算失败 ——
        那不是系统能力问题。
        """
        executed = self.succeeded + self.failed
        if not executed:
            return None
        return self.succeeded / executed

    def to_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "skipped": self.skipped,
            "waiting": self.waiting,
            "agent_mismatch": self.agent_mismatch,
            "successRate": self.success_rate,
        }


def collect_subtasks(
    steps: Iterable[Any],
    *,
    expected_agents: dict[str, str] | None = None,
) -> SubtaskReport:
    """从计划步骤里收集子任务结果。

    参数
        steps:          `PlanStep` 列表（任何有 status/agent_name 的对象）
        expected_agents: step_id -> 期望的 Agent 名（用于查派错）
    """
    report = SubtaskReport()
    for step in steps or []:
        status = str(getattr(step, "status", "") or "")
        agent = str(getattr(step, "agent_name", "") or "")
        step_id = str(getattr(step, "step_id", "") or "")
        expected = (expected_agents or {}).get(step_id)

        outcome = SubtaskOutcome(
            step_id=step_id,
            agent_name=agent,
            status=status,
            expected_agent=expected,
        )
        report.details.append(outcome)
        report.total += 1

        if outcome.succeeded:
            report.succeeded += 1
        elif outcome.skipped:
            report.skipped += 1
        elif status == "WAITING":
            report.waiting += 1
        else:
            report.failed += 1

        if not outcome.agent_correct:
            report.agent_mismatch += 1

    return report


# ---------------------------------------------------------------------------
# 并行正确性
# ---------------------------------------------------------------------------


@dataclass
class ParallelCase:
    """一条并行正确性用例。"""

    case_id: str
    # 实际执行时"同层并行"的步骤分组
    # [[step_a, step_b], [step_c]]
    layers: list[list[str]] = field(default_factory=list)
    # 期望的依赖关系：step -> 它依赖的步骤
    expected_depends_on: dict[str, list[str]] = field(default_factory=dict)
    # 实际观察到的依赖关系
    actual_depends_on: dict[str, list[str]] = field(default_factory=dict)

    @property
    def correct(self) -> bool:
        """并行正确性判定。

        两条规则：
        1. **不该并行的不能并行** —— 有依赖关系的两个步骤
           不能出现在同一层（并行执行等于后一步缺输入）；
        2. **该并行的不能串行** —— 无依赖关系的步骤
           不应该被拆到不同层（那说明白等了一轮，延迟翻倍）。

        第 1 条是**正确性**问题（结果可能错），
        第 2 条是**性能**问题（结果对但慢）——
        两者都算"并行正确性"不达标，但严重程度不同。
        """
        all_steps = [s for layer in self.layers for s in layer]

        # 规则 1：有依赖的步骤不得同层
        for layer in self.layers:
            for step in layer:
                deps = set(self.actual_depends_on.get(step, []))
                siblings = set(layer) - {step}
                if deps & siblings:
                    return False

        # 规则 2：无依赖的步骤不得被拆开（不在同一层）
        for step in all_steps:
            deps = set(self.expected_depends_on.get(step, []))
            if deps:
                continue
            # 这个步骤没有依赖 -> 它所在层里不该有别的步骤
            # （如果它和别的步骤同层，说明那个步骤也不该有依赖）
            for other in all_steps:
                if other == step:
                    continue
                if other not in self.expected_depends_on.get(step, []):
                    # other 与 step 无依赖 -> 必须同层
                    step_layer = next(
                        (i for i, l in enumerate(self.layers) if step in l), None
                    )
                    other_layer = next(
                        (i for i, l in enumerate(self.layers) if other in l), None
                    )
                    if (
                        step_layer is not None
                        and other_layer is not None
                        and step_layer != other_layer
                        and not self.expected_depends_on.get(other)
                    ):
                        return False
        return True


def parallel_correctness(cases: Iterable[ParallelCase]) -> float | None:
    """并行正确性。

    没有有效用例时返回 None。
    """
    scored = list(cases)
    if not scored:
        return None
    return sum(1 for c in scored if c.correct) / len(scored)


# ---------------------------------------------------------------------------
# Single vs Multi 对比
# ---------------------------------------------------------------------------


@dataclass
class ModeStats:
    """单个模式下的统计。"""

    mode: str = ""
    total: int = 0
    passed: int = 0
    avg_latency_ms: float | None = None
    avg_tokens: float | None = None
    avg_steps: float | None = None
    tool_errors: int = 0

    @property
    def success_rate(self) -> float | None:
        if not self.total:
            return None
        return self.passed / self.total

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "total": self.total,
            "passed": self.passed,
            "successRate": self.success_rate,
            "avgLatencyMs": self.avg_latency_ms,
            "avgTokens": self.avg_tokens,
            "avgSteps": self.avg_steps,
            "toolErrors": self.tool_errors,
        }


def compare_modes(
    single_cases: Iterable[Any],
    multi_cases: Iterable[Any],
) -> dict[str, Any]:
    """对比 Single 与 Multi 两种模式。

    为什么要对比
    ------------
    Multi 模式**不是**天然更好：
    - 多了路由、整合两次模型调用 -> 延迟与 token 都更高；
    - 多了子任务拆解 -> 有拆错的风险。

    只有**同一条用例**在两种模式下都跑过，才能比出"代价是什么、
    收益是什么"。单独的 Single 数字和单独的 Multi 数字**不可比**。

    返回
    ----
    {
        "single": {...},
        "multi": {...},
        "delta": {"successRate": +0.1, "avgLatencyMs": +1200, ...},
        "verdict": "..."   人类可读的一句话结论
    }
    """
    single_stats = _mode_stats("single", single_cases)
    multi_stats = _mode_stats("multi", multi_cases)

    delta: dict[str, Any] = {}
    if single_stats.success_rate is not None and multi_stats.success_rate is not None:
        delta["successRate"] = round(
            multi_stats.success_rate - single_stats.success_rate, 4
        )
    if (
        single_stats.avg_latency_ms is not None
        and multi_stats.avg_latency_ms is not None
    ):
        delta["avgLatencyMs"] = round(
            multi_stats.avg_latency_ms - single_stats.avg_latency_ms, 1
        )
    if (
        single_stats.avg_tokens is not None
        and multi_stats.avg_tokens is not None
    ):
        delta["avgTokens"] = round(
            multi_stats.avg_tokens - single_stats.avg_tokens, 1
        )

    verdict = _mode_verdict(single_stats, multi_stats, delta)
    return {
        "single": single_stats.to_dict(),
        "multi": multi_stats.to_dict(),
        "delta": delta,
        "verdict": verdict,
    }


def _mode_stats(mode: str, cases: Iterable[Any]) -> ModeStats:
    stats = ModeStats(mode=mode)
    latencies: list[float] = []
    tokens: list[int] = []
    steps: list[int] = []

    for case in cases or []:
        stats.total += 1
        if getattr(case, "passed", False):
            stats.passed += 1
        latency = getattr(case, "latency_ms", None)
        if latency is not None:
            latencies.append(float(latency))
        token = getattr(case, "token_usage", None)
        if token is not None:
            tokens.append(int(token))
        step = getattr(case, "steps", None)
        if step is not None:
            steps.append(int(step))
        stats.tool_errors += int(getattr(case, "tool_errors", 0) or 0)

    if latencies:
        stats.avg_latency_ms = round(sum(latencies) / len(latencies), 1)
    if tokens:
        stats.avg_tokens = round(sum(tokens) / len(tokens), 1)
    if steps:
        stats.avg_steps = round(sum(steps) / len(steps), 1)
    return stats


def _mode_verdict(
    single: ModeStats, multi: ModeStats, delta: dict[str, Any]
) -> str:
    """一句话结论 —— 说清楚"代价"和"收益"，不吹。"""
    if single.total == 0 or multi.total == 0:
        return (
            "两种模式的数据不足，无法对比"
            f"（single={single.total} 条，multi={multi.total} 条）"
        )

    parts: list[str] = []
    rate_delta = delta.get("successRate")
    if rate_delta is not None:
        if abs(rate_delta) < 0.01:
            parts.append("通过率基本持平")
        elif rate_delta > 0:
            parts.append(f"Multi 通过率高 {rate_delta:+.1%}")
        else:
            parts.append(f"Multi 通过率低 {rate_delta:+.1%}")

    latency_delta = delta.get("avgLatencyMs")
    if latency_delta is not None:
        parts.append(f"平均耗时 {latency_delta:+.0f} ms")

    token_delta = delta.get("avgTokens")
    if token_delta is not None:
        parts.append(f"平均 token {token_delta:+.0f}")

    return "；".join(parts) if parts else "无可对比数据"
