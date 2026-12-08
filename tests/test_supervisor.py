"""阶段 6 测试：Supervisor（Multi-Agent 调度者）。

覆盖任务书阶段 6 的验收标准：
- 单领域问题路由到正确的业务 Agent；
- 两个无依赖的子任务**并行**执行；
- 某个子任务失败时，最终回复**明确说明**；
- 不传 `mode` 时行为与改造前一致。

外加各子模块的边界：
- 结构化路由输出的解析（含围栏、前后解释文字、非法输出）；
- 规则兜底路由（模型不可用时）；
- 依赖分层（拓扑分层，同层并行、层间顺序）；
- 整合失败时降级为直接拼接摘要；
- 计划修订上限与追问轮数上限。
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from app.agent.runner import MODE_MULTI, MODE_SINGLE, AgentRunner, RunRequest
from app.agents.result import AgentResult, AgentStatus, PlanState, PlanStep
from app.agents.routing import (
    MODE_CLARIFY,
    MODE_DIRECT,
    MODE_MULTI as ROUTING_MULTI,
    RoutingDecision,
    RoutingStep,
    parse_routing_decision,
)
from app.agents.spec import AgentRegistry, AgentSpec
from app.agents.supervisor import (
    MAX_PLAN_REVISIONS,
    MAX_SUB_AGENT_TURNS,
    SupervisorAgent,
)
from app.controller.manus_controller import normalize_mode


# ---------------------------------------------------------------------------
# 6.1 结构化路由输出解析
# ---------------------------------------------------------------------------


def test_parse_routing_decision_plain_json():
    decision = parse_routing_decision(json.dumps({
        "mode": "multi",
        "steps": [
            {"agent": "OrderFulfilmentAgent", "task": "查订单状态", "depends_on": []},
        ],
    }))
    assert decision is not None
    assert decision.mode == ROUTING_MULTI
    assert len(decision.steps) == 1
    assert decision.steps[0].agent == "OrderFulfilmentAgent"
    assert decision.steps[0].task == "查订单状态"
    assert decision.steps[0].step_id == "s1"


def test_parse_routing_decision_with_code_fence():
    """模型常加 ```json 围栏 —— 必须能解析。"""
    raw = '```json\n{"mode": "direct", "direct_answer": "你好"}\n```'
    decision = parse_routing_decision(raw)
    assert decision is not None
    assert decision.mode == MODE_DIRECT
    assert decision.direct_answer == "你好"


def test_parse_routing_decision_with_surrounding_text():
    """模型常在 JSON 前后加解释 —— 必须能抠出 JSON。"""
    raw = '好的，我的计划是：\n{"mode": "multi", "steps": [{"agent": "A", "task": "t"}]}\n希望有帮助。'
    decision = parse_routing_decision(raw)
    assert decision is not None
    assert len(decision.steps) == 1


def test_parse_routing_decision_invalid_returns_none():
    """解析失败返回 None —— 让上层降级到规则路由。

    不做"尽力而为的修补"：半解析出来的计划可能派错 Agent。
    """
    assert parse_routing_decision("这不是 JSON") is None
    assert parse_routing_decision("") is None
    assert parse_routing_decision("[1, 2, 3]") is None


def test_parse_routing_decision_step_without_agent_rejects_whole_plan():
    """某一步没写 agent -> 整条计划作废。"""
    decision = parse_routing_decision(json.dumps({
        "mode": "multi",
        "steps": [
            {"agent": "A", "task": "t1"},
            {"task": "没有 agent"},
        ],
    }))
    assert decision is None


def test_parse_routing_decision_clarify_mode():
    decision = parse_routing_decision(json.dumps({
        "mode": "clarify",
        "steps": [],
        "need_clarify": True,
        "clarify_question": "请提供订单号",
    }))
    assert decision is not None
    assert decision.mode == MODE_CLARIFY
    assert decision.need_clarify is True
    assert decision.clarify_question == "请提供订单号"
    assert decision.is_empty is True


def test_parse_routing_decision_depends_on_index_converted():
    decision = parse_routing_decision(json.dumps({
        "mode": "multi",
        "steps": [
            {"agent": "A", "task": "t1", "depends_on": []},
            {"agent": "B", "task": "t2", "depends_on": [1]},
        ],
    }))
    assert decision is not None
    # depends_on 是步骤序号（从 1 开始）
    assert decision.steps[1].depends_on == [1]


def test_parse_routing_decision_clarify_without_question_becomes_false():
    """说"要追问"但没给问题 -> 不追问（否则会卡住）。"""
    decision = parse_routing_decision(json.dumps({
        "mode": "clarify",
        "steps": [],
        "need_clarify": True,
        "clarify_question": "",
    }))
    assert decision is not None
    assert decision.need_clarify is False


def test_parse_routing_decision_multi_without_steps_becomes_direct():
    decision = parse_routing_decision(json.dumps({"mode": "multi", "steps": []}))
    assert decision is not None
    assert decision.mode == MODE_DIRECT


# ---------------------------------------------------------------------------
# 6.1 规则兜底路由
# ---------------------------------------------------------------------------


def _registry_with(*specs: AgentSpec) -> AgentRegistry:
    registry = AgentRegistry(root=Path("nonexistent"))
    registry.scan()
    for spec in specs:
        registry.register(spec)
    return registry


def test_supervisor_route_by_rules_when_llm_unavailable():
    """模型不可用 -> 规则兜底路由。"""
    spec = AgentSpec(name="OrderAgent", description="订单", keywords=["订单", "物流"])
    supervisor = SupervisorAgent(registry=_registry_with(spec), llm=_BrokenLLM())

    decision = supervisor.route("我的订单到哪了")
    assert decision.mode == ROUTING_MULTI
    assert len(decision.steps) == 1
    assert decision.steps[0].agent == "OrderAgent"
    assert decision.channel == "rule"


def test_supervisor_route_by_rules_falls_back_to_general_agent():
    """规则没命中 -> 回退到通用客服 Agent（domains 为空的那个）。"""
    order = AgentSpec(name="OrderAgent", keywords=["订单"], domains=["order"])
    general = AgentSpec(name="GeneralAgent", description="通用", domains=[])
    supervisor = SupervisorAgent(registry=_registry_with(order, general), llm=_BrokenLLM())

    decision = supervisor.route("今天天气怎么样")
    assert decision.steps[0].agent == "GeneralAgent"
    assert decision.channel == "rule"


def test_supervisor_route_uses_llm_when_available():
    """模型可用 -> 走模型路由（结构化 JSON）。"""
    payload = json.dumps({
        "mode": "multi",
        "steps": [{"agent": "OrderAgent", "task": "查订单"}],
    })
    spec = AgentSpec(name="OrderAgent", description="订单", keywords=["订单"])
    llm = _ScriptedLLM([payload])
    supervisor = SupervisorAgent(registry=_registry_with(spec), llm=llm)

    decision = supervisor.route("我的订单")
    assert decision.channel == "llm"
    assert decision.steps[0].agent == "OrderAgent"
    assert llm.calls == 1


def test_supervisor_route_falls_back_when_llm_output_unparsable():
    """模型输出不可解析 -> 降级规则路由。"""
    spec = AgentSpec(name="OrderAgent", keywords=["订单"])
    llm = _ScriptedLLM(["这不是 JSON，是模型跑偏了"])
    supervisor = SupervisorAgent(registry=_registry_with(spec), llm=llm)

    decision = supervisor.route("我的订单")
    assert decision.channel == "rule"
    assert decision.steps[0].agent == "OrderAgent"


# ---------------------------------------------------------------------------
# 6.1c 依赖分层
# ---------------------------------------------------------------------------


def test_supervisor_layers_single_step():
    supervisor = SupervisorAgent(registry=_registry_with())
    state = PlanState()
    state.add_step(PlanStep(step_id="s1", agent_name="A"))
    layers = supervisor._layers(state)
    assert len(layers) == 1
    assert layers[0][0].step_id == "s1"


def test_supervisor_layers_two_independent_in_one_layer():
    """两个无依赖的步骤在同一层（可并行）。"""
    supervisor = SupervisorAgent(registry=_registry_with())
    state = PlanState()
    state.add_step(PlanStep(step_id="s1", agent_name="A"))
    state.add_step(PlanStep(step_id="s2", agent_name="B"))
    layers = supervisor._layers(state)
    assert len(layers) == 1
    assert {s.step_id for s in layers[0]} == {"s1", "s2"}


def test_supervisor_layers_dependency_splits_layers():
    """有依赖的步骤分到不同层（顺序执行）。"""
    supervisor = SupervisorAgent(registry=_registry_with())
    state = PlanState()
    state.add_step(PlanStep(step_id="s1", agent_name="A"))
    state.add_step(PlanStep(step_id="s2", agent_name="B", depends_on=["s1"]))
    layers = supervisor._layers(state)
    assert len(layers) == 2
    assert layers[0][0].step_id == "s1"
    assert layers[1][0].step_id == "s2"


def test_supervisor_layers_diamond_dependency():
    """菱形依赖：A -> B, A -> C, B&C -> D。分层应是 3 层。"""
    supervisor = SupervisorAgent(registry=_registry_with())
    state = PlanState()
    state.add_step(PlanStep(step_id="s1", agent_name="A"))
    state.add_step(PlanStep(step_id="s2", agent_name="B", depends_on=["s1"]))
    state.add_step(PlanStep(step_id="s3", agent_name="C", depends_on=["s1"]))
    state.add_step(PlanStep(step_id="s4", agent_name="D", depends_on=["s2", "s3"]))
    layers = supervisor._layers(state)
    assert [len(layer) for layer in layers] == [1, 2, 1]


def test_supervisor_layers_cycle_does_not_hang():
    """有环依赖不能死循环 —— 逐个顺序执行。"""
    supervisor = SupervisorAgent(registry=_registry_with())
    state = PlanState()
    state.add_step(PlanStep(step_id="s1", agent_name="A", depends_on=["s2"]))
    state.add_step(PlanStep(step_id="s2", agent_name="B", depends_on=["s1"]))
    layers = supervisor._layers(state)
    assert sum(len(layer) for layer in layers) == 2


def test_supervisor_build_plan_converts_depends_on_to_step_ids():
    supervisor = SupervisorAgent(registry=_registry_with())
    decision = RoutingDecision(
        mode=ROUTING_MULTI,
        steps=[
            RoutingStep(agent="A", task="t1", depends_on=[], step_id="s1"),
            RoutingStep(agent="B", task="t2", depends_on=[1], step_id="s2"),
        ],
    )
    state = supervisor._build_plan(decision)
    assert state.steps[1].depends_on == ["s1"]


# ---------------------------------------------------------------------------
# 6.1d 结果整合与降级
# ---------------------------------------------------------------------------


def test_supervisor_synthesize_uses_llm():
    llm = _ScriptedLLM(["您的订单已发货。"])
    supervisor = SupervisorAgent(registry=_registry_with(), llm=llm)
    results = [
        AgentResult(agent_name="OrderAgent", status=AgentStatus.SUCCESS, answer="已发货"),
    ]
    answer = supervisor.synthesize("我的订单到哪了", results)
    assert "已发货" in answer


def test_supervisor_synthesize_falls_back_to_concatenation():
    """整合调用失败 -> 降级为直接拼接摘要（不能给用户空白）。"""
    supervisor = SupervisorAgent(registry=_registry_with(), llm=_BrokenLLM())
    results = [
        AgentResult(agent_name="OrderAgent", status=AgentStatus.SUCCESS, answer="已发货"),
        AgentResult(agent_name="ProductAgent", status=AgentStatus.SUCCESS, answer="有货"),
    ]
    answer = supervisor.synthesize("问题", results)
    assert "已发货" in answer
    assert "有货" in answer


def test_supervisor_concatenation_states_failures_explicitly():
    """失败的部分必须明确说明 —— 不能说成"已完成"。"""
    results = [
        AgentResult(agent_name="OrderAgent", status=AgentStatus.SUCCESS, answer="已发货"),
        AgentResult(
            agent_name="ProductAgent",
            status=AgentStatus.FAILED,
            error_message="库存服务超时",
        ),
    ]
    text = SupervisorAgent._concatenate(results)
    assert "已发货" in text
    assert "未能完成" in text
    assert "库存服务超时" in text


def test_supervisor_concatenation_with_empty_results():
    assert SupervisorAgent._concatenate([]) != ""


# ---------------------------------------------------------------------------
# 6.3 工具集边界
# ---------------------------------------------------------------------------


def test_supervisor_tool_set_is_exactly_the_specified_four():
    """6.3：Supervisor 的工具只有 handoff/confirm_action/ask_human/terminate。"""
    supervisor = SupervisorAgent(registry=_registry_with())
    names = {t.name for t in supervisor.build_tools()}
    assert names == {"handoff", "confirm_action", "ask_human", "terminate"}


def test_supervisor_tool_set_excludes_business_tools():
    """Supervisor 不得直接持有业务工具 —— 否则会绕过调度自己查数据。"""
    supervisor = SupervisorAgent(registry=_registry_with())
    names = {t.name for t in supervisor.build_tools()}
    for business_tool in ("order_get", "knowledge_base", "logistics_track"):
        assert business_tool not in names


# ---------------------------------------------------------------------------
# 6.5 追问与修订上限
# ---------------------------------------------------------------------------


def test_supervisor_followup_limit():
    supervisor = SupervisorAgent(registry=_registry_with())
    assert supervisor.can_ask_followup("A") is True
    supervisor.record_followup("A")
    assert supervisor.can_ask_followup("A") is True
    supervisor.record_followup("A")
    assert supervisor.can_ask_followup("A") is False


def test_supervisor_default_limits_match_spec():
    """任务书：子 Agent 最多 2 轮追问，计划修订上限默认 5 次。"""
    assert MAX_SUB_AGENT_TURNS == 2
    assert MAX_PLAN_REVISIONS == 5
    supervisor = SupervisorAgent(registry=_registry_with())
    assert supervisor.max_sub_turns == 2
    assert supervisor.max_revisions == 5


def test_supervisor_revision_limit_blocks_further_revisions():
    supervisor = SupervisorAgent(registry=_registry_with())
    decision = RoutingDecision(mode=ROUTING_MULTI)
    for _ in range(MAX_PLAN_REVISIONS):
        assert supervisor.revise(decision) is True
    assert supervisor.can_revise() is False
    assert supervisor.revise(decision) is False
    assert supervisor.revision_count == MAX_PLAN_REVISIONS


def test_supervisor_revision_limit_result_mentions_human():
    supervisor = SupervisorAgent(registry=_registry_with())
    result = supervisor._revision_limit_result()
    assert result.status == AgentStatus.FAILED
    assert result.error_code == "PLAN_REVISION_LIMIT"
    assert "人工" in result.error_message


def test_supervisor_revision_limit_is_recorded_in_trace():
    """6.5：修订超限要在 Trace 里记录原因。

    没有这条记录，事后无法区分「任务正常完成」与
    「卡在修订循环里被迫转人工」。
    """
    from app.agent.trace import AgentTrace, StepKind, StepStatus

    trace = AgentTrace(task_id="t1", agent_name="SupervisorAgent")
    supervisor = SupervisorAgent(registry=_registry_with())
    supervisor.trace = trace

    decision = RoutingDecision(mode=ROUTING_MULTI)
    for _ in range(MAX_PLAN_REVISIONS):
        supervisor.revise(decision)
    assert supervisor.revise(decision) is False

    limit_steps = [
        s for s in trace.steps
        if s.kind == StepKind.PLAN_UPDATED and s.plan_step_type == "revision_limit"
    ]
    assert len(limit_steps) == 1
    assert limit_steps[0].status == StepStatus.FAILED
    assert "上限" in limit_steps[0].extra["reason"]
    assert limit_steps[0].extra["max_revisions"] == MAX_PLAN_REVISIONS


# ---------------------------------------------------------------------------
# 6.4 模式选择
# ---------------------------------------------------------------------------


def test_normalize_mode_unset_returns_none():
    """不传 mode -> None（行为与改造前一致）。"""
    assert normalize_mode(None) is None
    assert normalize_mode("") is None
    assert normalize_mode("   ") is None


def test_normalize_mode_valid():
    assert normalize_mode("single") == "single"
    assert normalize_mode("MULTI") == "multi"
    assert normalize_mode(" multi ") == "multi"


def test_normalize_mode_invalid_returns_empty_sentinel():
    assert normalize_mode("bogus") == ""


def test_resolve_mode_defaults_to_single():
    """不传 mode 且无跨域信号 -> single。"""
    runner = AgentRunner()
    request = RunRequest(message="你好")
    assert runner.resolve_mode(request) == MODE_SINGLE


def test_resolve_mode_explicit_single_beats_cross_domain():
    """显式 single 优先于跨域信号 —— 调用方能关掉自动切换。"""
    runner = AgentRunner()
    request = RunRequest(message="我的订单和会员", mode=MODE_SINGLE, is_cross_domain=True)
    assert runner.resolve_mode(request) == MODE_SINGLE


def test_resolve_mode_explicit_multi():
    runner = AgentRunner()
    request = RunRequest(message="你好", mode=MODE_MULTI)
    assert runner.resolve_mode(request) == MODE_MULTI


def test_resolve_mode_auto_multi_on_cross_domain_signal():
    runner = AgentRunner()
    request = RunRequest(message="我的订单和会员", mode=None, is_cross_domain=True)
    assert runner.resolve_mode(request) == MODE_MULTI


# ---------------------------------------------------------------------------
# 集成：Supervisor.run 产出事件
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_supervisor_run_direct_mode_emits_plan_and_text():
    """空计划 -> 直接回复，产出 plan + text + done 事件。"""
    payload = json.dumps({"mode": "direct", "direct_answer": "您好，很高兴为您服务。"})
    supervisor = SupervisorAgent(registry=_registry_with(), llm=_ScriptedLLM([payload]))

    events = []
    async for event in supervisor.run("你好"):
        events.append(event)

    types = [e["type"] for e in events]
    assert "plan" in types
    assert "text" in types
    assert types[-1] == "done"
    text = "".join(e["content"] for e in events if e["type"] == "text")
    assert "很高兴为您服务" in text


@pytest.mark.asyncio
async def test_supervisor_run_clarify_mode():
    payload = json.dumps({
        "mode": "clarify",
        "steps": [],
        "need_clarify": True,
        "clarify_question": "请提供您的订单号。",
    })
    supervisor = SupervisorAgent(registry=_registry_with(), llm=_ScriptedLLM([payload]))

    events = []
    async for event in supervisor.run("我的订单"):
        events.append(event)

    text = "".join(e["content"] for e in events if e["type"] == "text")
    assert "请提供您的订单号" in text


@pytest.mark.asyncio
async def test_supervisor_run_emits_agent_events_for_each_step(monkeypatch):
    """每个子 Agent 完成都要产出 agent 事件。"""
    payload = json.dumps({
        "mode": "multi",
        "steps": [{"agent": "AgentA", "task": "t1"}],
    })
    registry = _registry_with(AgentSpec(name="AgentA", description="a"))
    supervisor = SupervisorAgent(registry=registry, llm=_ScriptedLLM([payload]))

    # 替换步骤执行，避免真的跑 Agent
    async def _fake_step(step):
        result = AgentResult(agent_name="AgentA", status=AgentStatus.SUCCESS, answer="ok")
        step.status = "DONE"
        return result

    monkeypatch.setattr(supervisor, "_execute_step", _fake_step)

    events = []
    async for event in supervisor.run("问题"):
        events.append(event)

    agent_events = [e for e in events if e["type"] == "agent"]
    assert len(agent_events) == 1
    assert agent_events[0]["data"]["agent"] == "AgentA"


@pytest.mark.asyncio
async def test_supervisor_runs_independent_steps_in_parallel(monkeypatch):
    """两个无依赖的子任务并行执行（总耗时 < 串行之和）。"""
    payload = json.dumps({
        "mode": "multi",
        "steps": [
            {"agent": "AgentA", "task": "t1"},
            {"agent": "AgentB", "task": "t2"},
        ],
    })
    registry = _registry_with(
        AgentSpec(name="AgentA", description="a"),
        AgentSpec(name="AgentB", description="b"),
    )
    supervisor = SupervisorAgent(registry=registry, llm=_ScriptedLLM([payload]))

    concurrent = {"max": 0, "current": 0}

    async def _fake_step(step):
        concurrent["current"] += 1
        concurrent["max"] = max(concurrent["max"], concurrent["current"])
        await asyncio.sleep(0.05)
        concurrent["current"] -= 1
        result = AgentResult(agent_name=step.agent_name, status=AgentStatus.SUCCESS, answer="ok")
        step.status = "DONE"
        return result

    monkeypatch.setattr(supervisor, "_execute_step", _fake_step)

    started = time.perf_counter()
    async for _ in supervisor.run("问题"):
        pass
    elapsed = time.perf_counter() - started

    # 两个步骤真的并发（而不是串行）
    assert concurrent["max"] == 2
    # 串行需要 0.1s，并行约 0.05s
    assert elapsed < 0.09


@pytest.mark.asyncio
async def test_supervisor_runs_dependent_steps_sequentially(monkeypatch):
    """有依赖的子任务必须顺序执行（后一步要等前一步的结果）。"""
    payload = json.dumps({
        "mode": "multi",
        "steps": [
            {"agent": "AgentA", "task": "t1"},
            {"agent": "AgentB", "task": "t2", "depends_on": [1]},
        ],
    })
    registry = _registry_with(
        AgentSpec(name="AgentA", description="a"),
        AgentSpec(name="AgentB", description="b"),
    )
    supervisor = SupervisorAgent(registry=registry, llm=_ScriptedLLM([payload]))

    order: list[str] = []

    async def _fake_step(step):
        order.append(f"start:{step.agent_name}")
        await asyncio.sleep(0.02)
        order.append(f"end:{step.agent_name}")
        result = AgentResult(agent_name=step.agent_name, status=AgentStatus.SUCCESS, answer="ok")
        step.status = "DONE"
        return result

    monkeypatch.setattr(supervisor, "_execute_step", _fake_step)

    async for _ in supervisor.run("问题"):
        pass

    # A 完全结束后 B 才开始
    assert order == ["start:AgentA", "end:AgentA", "start:AgentB", "end:AgentB"]


@pytest.mark.asyncio
async def test_supervisor_failed_step_is_explicit_in_final_answer(monkeypatch):
    """某个子任务失败 -> 最终回复明确说明失败。"""
    payload = json.dumps({
        "mode": "multi",
        "steps": [{"agent": "AgentA", "task": "t1"}],
    })
    registry = _registry_with(AgentSpec(name="AgentA", description="a"))
    supervisor = SupervisorAgent(registry=registry, llm=_BrokenLLM())

    async def _failing_step(step):
        result = AgentResult(
            agent_name="AgentA",
            status=AgentStatus.FAILED,
            error_message="订单服务不可用",
        )
        step.status = "FAILED"
        return result

    monkeypatch.setattr(supervisor, "_execute_step", _failing_step)

    events = []
    async for event in supervisor.run("问题"):
        events.append(event)

    text = "".join(e["content"] for e in events if e["type"] == "text")
    assert "未能完成" in text
    assert "订单服务不可用" in text


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------


class _BrokenLLM:
    """总是抛异常的 LLM（模拟欠费 / 网络不通）。"""

    model = "broken-model"

    def ask_tool(self, messages, system_msgs=None, tools=None):
        raise RuntimeError("模型服务不可用")

    def ask_tool_with_usage(self, messages, system_msgs=None, tools=None):
        raise RuntimeError("模型服务不可用")

    def ask_tool_stream(self, messages, system_msgs=None, tools=None):
        raise RuntimeError("模型服务不可用")
        yield  # pragma: no cover


class _ScriptedLLM:
    """按脚本返回固定内容的 LLM。"""

    model = "scripted-model"

    def __init__(self, scripts):
        self.scripts = list(scripts)
        self.calls = 0

    def _next(self):
        self.calls += 1
        if not self.scripts:
            return _Resp("（脚本耗尽）")
        item = self.scripts.pop(0)
        return _Resp(item)

    def ask_tool(self, messages, system_msgs=None, tools=None):
        return self._next()

    def ask_tool_with_usage(self, messages, system_msgs=None, tools=None):
        return self._next(), _Usage()

    def ask_tool_stream(self, messages, system_msgs=None, tools=None):
        resp = self._next()
        yield ("text", resp.content)
        yield ("usage", _Usage())


class _Resp:
    def __init__(self, content):
        self.content = content
        self.tool_calls = []


class _Usage:
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
