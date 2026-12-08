"""阶段 6 路由评测的测试（`app/agents/routing_eval.py`）。

任务书阶段 6 验收：「路由准确率不低于 90%」。

这里测的是**评测框架本身**与**规则通道**（零 LLM 调用，可离线跑）。
纯模型通道需要真实模型调用，属于集成测试，不在这里跑。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.agents.routing_eval import (
    ACCURACY_THRESHOLD,
    RoutingEvalCase,
    eval_effective_channel,
    eval_rule_channel,
    load_dataset,
    render_report,
    save_dataset,
)
from app.agents.spec import get_agent_registry


def test_dataset_exists_and_is_not_empty():
    cases = load_dataset()
    assert cases, "路由评测数据集不能为空"
    assert len(cases) >= 20


def test_dataset_has_valid_expected_agents():
    """用例里的 expected_agent 必须是真实注册的业务 Agent。"""
    registry = get_agent_registry()
    known = set(registry.names())
    for case in load_dataset():
        assert case.expected_agent in known, (
            f"{case.case_id} 期望的 Agent 不存在：{case.expected_agent}"
        )


def test_dataset_covers_both_agents():
    """数据集必须覆盖多个 Agent —— 只测一个的话准确率没有意义。"""
    expected = {c.expected_agent for c in load_dataset()}
    assert len(expected) >= 2


def test_rule_channel_accuracy_meets_threshold():
    """规则兜底通道的准确率必须达到 90% 验收线。

    规则通道是模型不可用（欠费/超时）时唯一的保障，
    它的准确率直接决定系统在降级状态下的可用性。
    """
    cases = load_dataset()
    report = eval_rule_channel(cases)
    assert report.total == len(cases)
    assert report.accuracy >= ACCURACY_THRESHOLD, (
        f"规则通道准确率 {report.accuracy:.2%} < {ACCURACY_THRESHOLD:.0%}；"
        f"失败的用例："
        f"{[c.case_id for c in report.cases if not c.correct]}"
    )


def test_rule_channel_is_deterministic():
    """规则通道必须确定性 —— 同一输入两次结果相同。"""
    cases = load_dataset()
    first = eval_rule_channel(cases)
    second = eval_rule_channel(cases)
    assert [c.actual_agent for c in first.cases] == [
        c.actual_agent for c in second.cases
    ]


def test_effective_channel_falls_back_to_rules_when_model_unavailable():
    """模型不可用 -> 实际生效通道等于规则通道（兜底生效）。"""
    from tests.test_supervisor import _BrokenLLM

    cases = load_dataset()
    report = eval_effective_channel(cases, llm=_BrokenLLM())
    rule_report = eval_rule_channel(cases)

    assert report.accuracy == rule_report.accuracy
    assert report.accuracy >= ACCURACY_THRESHOLD


def test_channel_report_serialization():
    cases = load_dataset()
    report = eval_rule_channel(cases)
    data = report.to_dict()
    assert data["total"] == len(cases)
    assert data["threshold"] == ACCURACY_THRESHOLD
    assert len(data["cases"]) == len(cases)
    # 可 JSON 序列化
    json.dumps(data, ensure_ascii=False)


def test_render_report_contains_summary():
    cases = load_dataset()
    report = eval_rule_channel(cases)
    text = render_report([report])
    assert "路由准确率" in text
    assert "rule" in text
    assert "✅" in text or "❌" in text


def test_dataset_save_and_load_roundtrip(tmp_path):
    """数据集可保存/加载 —— 保证能增量扩充用例。"""
    cases = [
        RoutingEvalCase(
            case_id="x1",
            question="我的订单到哪了",
            expected_agent="OrderFulfilmentAgent",
            note="测试",
        )
    ]
    path = tmp_path / "dataset.json"
    save_dataset(cases, path)
    loaded = load_dataset(path)
    assert len(loaded) == 1
    assert loaded[0].case_id == "x1"
    assert loaded[0].expected_agent == "OrderFulfilmentAgent"
