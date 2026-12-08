"""阶段 5 测试：Multi-Agent 基础设施。

覆盖任务书阶段 5 的验收标准：
- 用 FakeLLM 驱动的业务 Agent 能通过 `AgentAsTool` 返回合法的 `AgentResult`；
- 子轨迹的 `parent_task_id` 正确，轨迹查询接口能按根任务聚合；
- Single 路径的测试不受影响。

同时覆盖各个子模块的边界：
- `AgentSpec` 校验（非法 risk / data_scope 必须报错，不能半配置跑起来）；
- YAML 解析（列表 / 嵌套 dict / 行内列表）；
- `PlanState` 的依赖调度（ready_steps / has_blocked_steps）；
- 子 Harness 超时不得超过父级剩余时间。
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from app.agent.context import (
    current_root_task_id,
    current_task_id,
    current_user_id,
    execution_context,
)
from app.agent.state import AgentExecutionState
from app.agent.trace import (
    AgentTrace,
    BusinessEventKind,
    StepKind,
    StepStatus,
)
from app.agents.agent_as_tool import AgentAsTool, _snake
from app.agents.builder import build_business_agent, build_harness_limits
from app.agents.result import (
    AgentResult,
    AgentStatus,
    PlanState,
    PlanStep,
    PlanStepStatus,
)
from app.agents.spec import (
    AgentRegistry,
    AgentSpec,
    AgentSpecError,
    parse_agent_yaml,
)


# ---------------------------------------------------------------------------
# 5.1 AgentSpec / AgentRegistry
# ---------------------------------------------------------------------------


def test_agent_spec_defaults():
    spec = AgentSpec(name="OrderAgent")
    spec.validate()
    assert spec.name == "OrderAgent"
    assert spec.risk == "low"
    assert spec.data_scope == "none"
    assert spec.enabled is True
    assert spec.tools == ()


def test_agent_spec_validate_rejects_bad_risk():
    with pytest.raises(AgentSpecError):
        AgentSpec(name="X", risk="critical").validate()


def test_agent_spec_validate_rejects_bad_data_scope():
    with pytest.raises(AgentSpecError):
        AgentSpec(name="X", data_scope="everything").validate()


def test_agent_spec_validate_rejects_empty_name():
    with pytest.raises(AgentSpecError):
        AgentSpec(name="").validate()


def test_agent_spec_match_score():
    spec = AgentSpec(name="OrderAgent", keywords=["订单", "物流"], intents=[r"订单.*状态"])
    score, hits = spec.match_score("我的订单现在什么状态")
    assert score > 0
    assert hits


def test_agent_spec_match_score_zero_when_no_hit():
    spec = AgentSpec(name="OrderAgent", keywords=["订单"])
    score, hits = spec.match_score("今天天气怎么样")
    assert score == 0
    assert hits == []


def test_agent_spec_to_dict_roundtrip():
    spec = AgentSpec(name="X", description="d", tools=("a", "b"), domains=["order"])
    data = spec.to_dict()
    assert data["name"] == "X"
    assert data["tools"] == ["a", "b"]
    assert data["domains"] == ["order"]


# --- YAML 解析 -------------------------------------------------------------


def test_parse_agent_yaml_flat_and_list():
    text = """
name: TestAgent
description: 描述
tools:
  - tool_a
  - tool_b
enabled: true
"""
    data = parse_agent_yaml(text)
    assert data["name"] == "TestAgent"
    assert data["tools"] == ["tool_a", "tool_b"]
    assert data["enabled"] is True


def test_parse_agent_yaml_nested_dict():
    text = """
name: TestAgent
limits:
  max_steps: 8
  total_timeout: 60
prompt_ids:
  system: customer_service.system
"""
    data = parse_agent_yaml(text)
    assert data["limits"] == {"max_steps": 8, "total_timeout": 60}
    assert data["prompt_ids"] == {"system": "customer_service.system"}


def test_parse_agent_yaml_inline_list():
    data = parse_agent_yaml("tools: [a, b]\nname: X")
    assert data["tools"] == ["a", "b"]
    assert data["name"] == "X"


def test_parse_agent_yaml_comments_ignored():
    data = parse_agent_yaml("# 注释\nname: X  # 行尾注释\n")
    assert data["name"] == "X"


# --- 注册表 ----------------------------------------------------------------


def test_agent_registry_scan_real_dir():
    """扫描真实的 app/agents/ 目录（阶段 5 已落 OrderFulfilmentAgent）。"""
    registry = AgentRegistry().scan()
    assert registry.load_errors == []
    assert "OrderFulfilmentAgent" in registry
    spec = registry.get("OrderFulfilmentAgent")
    assert spec is not None
    assert "order_get" in spec.tools
    assert spec.data_scope == "own"
    # 嵌套字段必须被正确解析（limits / prompt_ids 是嵌套 dict）
    assert spec.limits["max_steps"] == 8
    assert spec.prompt_ids["system"] == "customer_service.system"


def test_agent_registry_register_runtime():
    registry = AgentRegistry(root=Path("nonexistent"))
    registry.scan()
    spec = AgentSpec(name="RuntimeAgent", description="运行时注册")
    registry.register(spec)
    assert registry.has("RuntimeAgent")
    assert registry.get("RuntimeAgent") is spec


def test_agent_registry_invalid_spec_is_skipped_not_crashed():
    """非法配置的 Agent 应当被跳过并记 error，而不是让整个注册表挂掉。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bad = root / "bad_agent"
        bad.mkdir()
        (bad / "agent.yaml").write_text(
            "name: BadAgent\nrisk: super-critical\n", encoding="utf-8"
        )
        good = root / "good_agent"
        good.mkdir()
        (good / "agent.yaml").write_text(
            "name: GoodAgent\ndescription: ok\n", encoding="utf-8"
        )

        registry = AgentRegistry(root=root).scan()
        assert registry.names() == ["GoodAgent"]
        assert len(registry.load_errors) == 1


def test_agent_registry_route_by_rules():
    registry = AgentRegistry(root=Path("nonexistent"))
    registry.scan()
    registry.register(AgentSpec(name="OrderAgent", keywords=["订单", "物流"]))
    registry.register(AgentSpec(name="ProductAgent", keywords=["商品", "价格"]))

    spec = registry.route_by_rules("我的订单到哪了")
    assert spec is not None
    assert spec.name == "OrderAgent"


def test_agent_registry_route_by_rules_tie_returns_none():
    """平票时不该硬选 —— 让上层走模型路由。"""
    registry = AgentRegistry(root=Path("nonexistent"))
    registry.scan()
    registry.register(AgentSpec(name="A", keywords=["查询"]))
    registry.register(AgentSpec(name="B", keywords=["查询"]))
    assert registry.route_by_rules("查询一下") is None


def test_agent_registry_route_by_rules_no_match():
    registry = AgentRegistry(root=Path("nonexistent"))
    registry.scan()
    registry.register(AgentSpec(name="A", keywords=["订单"]))
    assert registry.route_by_rules("今天天气") is None


# ---------------------------------------------------------------------------
# 5.2 AgentResult / PlanStep / PlanState
# ---------------------------------------------------------------------------


def test_agent_result_success_and_text():
    result = AgentResult(
        agent_name="OrderAgent",
        status=AgentStatus.SUCCESS,
        answer="你的订单已发货",
        tool_calls=["order_get"],
    )
    assert result.success is True
    text = result.to_text()
    assert "OrderAgent" in text
    assert "已发货" in text


def test_agent_result_failure_not_success():
    result = AgentResult(agent_name="X", status=AgentStatus.FAILED, error_message="炸了")
    assert result.success is False
    assert "炸了" in result.to_text()


def test_agent_result_partial_is_success():
    """PARTIAL 表示"部分成功" —— 父级仍能拿到内容，但要知道不完全可靠。"""
    result = AgentResult(agent_name="X", status=AgentStatus.PARTIAL)
    assert result.success is True


def test_agent_result_to_dict():
    result = AgentResult(agent_name="X", root_task_id="r1")
    data = result.to_dict()
    assert data["agent_name"] == "X"
    assert data["root_task_id"] == "r1"
    assert data["status"] == "SUCCESS"


def test_plan_state_ready_steps_respects_dependencies():
    state = PlanState()
    first = state.add_step(PlanStep(step_id="s1", agent_name="A", task="查订单"))
    second = state.add_step(
        PlanStep(step_id="s2", agent_name="B", task="建工单", depends_on=["s1"])
    )

    ready = state.ready_steps()
    assert [s.step_id for s in ready] == ["s1"]

    first.status = PlanStepStatus.DONE
    ready = state.ready_steps()
    assert [s.step_id for s in ready] == ["s2"]
    assert second.depends_on == ["s1"]


def test_plan_state_blocked_steps_after_failure():
    state = PlanState()
    first = state.add_step(PlanStep(step_id="s1", agent_name="A"))
    state.add_step(PlanStep(step_id="s2", agent_name="B", depends_on=["s1"]))

    first.status = PlanStepStatus.FAILED
    assert state.has_blocked_steps() is True
    assert state.any_failed() is True
    assert state.is_complete() is False


def test_plan_state_waiting_steps():
    state = PlanState()
    step = state.add_step(PlanStep(step_id="s1"))
    step.status = PlanStepStatus.WAITING
    assert len(state.waiting_steps()) == 1
    # WAITING 不是终态 —— 计划还没完
    assert state.is_complete() is False


def test_plan_state_complete_when_all_terminal():
    state = PlanState()
    step = state.add_step(PlanStep(step_id="s1"))
    step.status = PlanStepStatus.DONE
    assert state.is_complete() is True


def test_plan_state_revise_bumps_version():
    state = PlanState()
    assert state.version == 1
    assert state.revise() == 2
    assert state.version == 2


def test_plan_state_to_dict():
    state = PlanState(root_task_id="r1")
    state.add_step(PlanStep(step_id="s1", agent_name="A", task="t"))
    data = state.to_dict()
    assert data["root_task_id"] == "r1"
    assert len(data["steps"]) == 1


def test_plan_step_status_terminal_and_blocking():
    assert PlanStepStatus.DONE.is_terminal is True
    assert PlanStepStatus.PENDING.is_terminal is False
    assert PlanStepStatus.FAILED.is_blocking is True
    assert PlanStepStatus.WAITING.is_blocking is True
    assert PlanStepStatus.DONE.is_blocking is False


# ---------------------------------------------------------------------------
# 5.4 状态与 Trace 扩展
# ---------------------------------------------------------------------------


def test_execution_state_root_task_id_defaults_to_task_id():
    """Single Agent 模式下 root_task_id 应该自动等于 task_id（否则聚合时记录消失）。"""
    state = AgentExecutionState()
    assert state.root_task_id == state.task_id
    assert state.parent_task_id is None


def test_execution_state_keeps_explicit_root_task_id():
    state = AgentExecutionState(root_task_id="root-1", parent_task_id="parent-1")
    assert state.root_task_id == "root-1"
    assert state.parent_task_id == "parent-1"
    data = state.to_dict()
    assert data["root_task_id"] == "root-1"
    assert data["parent_task_id"] == "parent-1"


def test_trace_has_root_and_parent_task_id():
    trace = AgentTrace(task_id="t1", root_task_id="r1", parent_task_id="p1")
    data = trace.to_dict()
    assert data["root_task_id"] == "r1"
    assert data["parent_task_id"] == "p1"


def test_trace_business_event_kinds_exist():
    """阶段 5 要求新增 4 个业务事件类型。"""
    for name in (
        "PLAN_UPDATED",
        "CONFIRMATION_GRANTED",
        "TICKET_CREATED",
        "HANDOFF",
    ):
        assert name in BusinessEventKind
        assert name in StepKind


def test_trace_record_business_event():
    trace = AgentTrace(task_id="t1")
    step = trace.record_business_event(
        BusinessEventKind.TICKET_CREATED,
        summary="已创建工单",
        ticket_id="TK001",
    )
    assert step.kind == StepKind.TICKET_CREATED
    assert step.extra["ticket_id"] == "TK001"
    assert step.extra["summary"] == "已创建工单"


def test_trace_plan_step_fields():
    trace = AgentTrace(task_id="t1")
    step = trace.record(
        StepKind.PLAN_STEP,
        plan_step_id="s1",
        plan_step_type="query_order",
        plan_version=2,
    )
    data = step.to_dict()
    assert data["plan_step_id"] == "s1"
    assert data["plan_step_type"] == "query_order"
    assert data["plan_version"] == 2


def test_trace_business_event_redacts_secrets():
    """业务事件里的敏感字段在**序列化时**脱敏（Trace 只存脱敏后的结果）。"""
    trace = AgentTrace(task_id="t1")
    step = trace.record_business_event(
        BusinessEventKind.HANDOFF,
        summary="转人工",
        api_key="sk-abcdefghijklmnop",
    )
    serialized = step.to_dict()
    assert serialized["extra"]["api_key"] == "[REDACTED]"
    # 原始 extra 不会被写进 Trace（只有 to_dict 的结果会落盘）
    assert trace.to_dict()["steps"][-1]["extra"]["api_key"] == "[REDACTED]"


# ---------------------------------------------------------------------------
# 5.3 AgentAsTool
# ---------------------------------------------------------------------------


def test_snake_name_conversion():
    assert _snake("OrderFulfilmentAgent") == "order_fulfilment_agent"
    assert _snake("CRMAgent") == "crm_agent"
    assert _snake("A") == "a"


def test_agent_as_tool_name_and_param():
    spec = AgentSpec(name="OrderAgent", description="处理订单", tools=("order_get",))
    tool = AgentAsTool(spec)
    assert tool.name == "delegate_to_order_agent"
    param = tool.to_param()
    assert param["name"] == "delegate_to_order_agent"
    assert "task" in param["parameters"]["properties"]


def test_agent_as_tool_sync_run_raises():
    spec = AgentSpec(name="OrderAgent")
    tool = AgentAsTool(spec)
    with pytest.raises(NotImplementedError):
        tool._run(task="x")


def test_build_harness_limits_from_spec():
    spec = AgentSpec(name="X", limits={"max_steps": 5, "total_timeout": 30})
    limits = build_harness_limits(spec)
    assert limits is not None
    assert limits.max_steps == 5
    assert limits.total_timeout == 30


def test_build_harness_limits_ignores_unknown_keys():
    spec = AgentSpec(name="X", limits={"max_steps": 5, "unknown_key": 1})
    limits = build_harness_limits(spec)
    assert limits is not None
    assert limits.max_steps == 5


def test_build_harness_limits_none_when_empty():
    assert build_harness_limits(AgentSpec(name="X")) is None


def test_agent_as_tool_child_timeout_not_exceed_parent_remaining():
    """核心约束：子 Harness 超时不得超过父级剩余时间。"""
    spec = AgentSpec(name="OrderAgent")
    parent = type("P", (), {})()
    parent.execution = AgentExecutionState()
    parent.execution.started_at = time.time() - 10  # 父级已跑 10 秒
    parent.total_timeout = 30  # 父级总超时 30 秒 -> 剩余 20 秒

    tool = AgentAsTool(spec, parent_agent=parent, tool_timeout=600)
    limits = tool._child_limits()
    # 子级超时必须 <= 父级剩余（20s），而不能是 600s
    assert limits.total_timeout is not None
    assert limits.total_timeout <= 20.0


def test_agent_as_tool_child_timeout_uses_min_of_spec_and_parent():
    spec = AgentSpec(name="OrderAgent", limits={"total_timeout": 5})
    parent = type("P", (), {})()
    parent.execution = AgentExecutionState()
    parent.execution.started_at = time.time()
    parent.total_timeout = 300

    tool = AgentAsTool(spec, parent_agent=parent, tool_timeout=600)
    limits = tool._child_limits()
    assert limits.total_timeout is not None
    assert limits.total_timeout <= 5.0


def test_agent_as_tool_no_parent_keeps_own_timeout():
    spec = AgentSpec(name="OrderAgent")
    tool = AgentAsTool(spec, tool_timeout=42)
    limits = tool._child_limits()
    assert limits.total_timeout is not None
    assert 40 < limits.total_timeout <= 42


def test_agent_as_tool_no_parent_timeout_means_unbounded():
    spec = AgentSpec(name="OrderAgent")
    tool = AgentAsTool(spec, tool_timeout=None)
    limits = tool._child_limits()
    assert limits.total_timeout is None


def test_build_business_agent_uses_spec_tools():
    spec = AgentSpec(
        name="OrderAgent",
        description="处理订单",
        tools=("order_get", "terminate"),
    )
    agent = build_business_agent(spec)
    assert agent.name == "OrderAgent"
    assert set(agent.available_tools.names()) >= {"order_get", "terminate"}


# ---------------------------------------------------------------------------
# 5.3 + 5.5 集成：FakeLLM 驱动的子 Agent
# ---------------------------------------------------------------------------


class _StubParent:
    """最小父 Agent 替身（只需要 execution 与 trace）。"""

    def __init__(self, task_id: str = "parent-task", total_timeout: float | None = 60):
        self.execution = AgentExecutionState(task_id=task_id)
        self.execution.started_at = time.time()
        self.trace = AgentTrace(task_id=task_id, root_task_id=task_id)
        self.total_timeout = total_timeout


@pytest.mark.asyncio
async def test_agent_as_tool_returns_valid_agent_result(monkeypatch):
    """FakeLLM 驱动的业务 Agent 能通过 AgentAsTool 返回合法的 AgentResult。"""
    from tests.fakes import FakeLLM

    fake_llm = FakeLLM(["你的订单 SO2026120110001 已发货，预计明天送达。"])

    spec = AgentSpec(
        name="OrderAgent",
        description="处理订单",
        tools=("terminate",),
    )

    # 让 builder 用 FakeLLM
    import app.agents.builder as builder_mod

    monkeypatch.setattr(
        builder_mod, "build_business_agent",
        lambda sp, role="customer", llm=None: _make_stub_agent(sp, fake_llm),
    )

    parent = _StubParent()
    tool = AgentAsTool(spec, parent_agent=parent, llm=fake_llm)

    with execution_context(task_id="root-1", root_task_id="root-1", user_id="C1001"):
        result = await tool.run_agent("查一下我的订单")

    assert isinstance(result, AgentResult)
    assert result.agent_name == "OrderAgent"
    assert result.status == AgentStatus.SUCCESS
    assert "已发货" in result.answer
    assert result.root_task_id == "root-1"
    assert result.task_id and result.task_id != "root-1"


@pytest.mark.asyncio
async def test_agent_as_tool_writes_result_to_parent_trace(monkeypatch):
    """子结果摘要必须写回父 Trace（阶段 5.5 的明确要求）。"""
    from tests.fakes import FakeLLM

    fake_llm = FakeLLM(["订单已发货。"])
    spec = AgentSpec(name="OrderAgent", tools=("terminate",))

    import app.agents.builder as builder_mod

    monkeypatch.setattr(
        builder_mod, "build_business_agent",
        lambda sp, role="customer", llm=None: _make_stub_agent(sp, fake_llm),
    )

    parent = _StubParent()
    tool = AgentAsTool(spec, parent_agent=parent, llm=fake_llm)

    with execution_context(task_id="root-1", root_task_id="root-1", user_id="C1001"):
        await tool.run_agent("查订单")

    kinds = [s.kind for s in parent.trace.steps]
    assert StepKind.AGENT_DISPATCH in kinds
    assert StepKind.AGENT_RESULT in kinds

    result_step = next(s for s in parent.trace.steps if s.kind == StepKind.AGENT_RESULT)
    assert result_step.extra["target_agent"] == "OrderAgent"
    assert result_step.extra["child_status"] == "SUCCESS"
    assert "已发货" in (result_step.tool_result_summary or "")


@pytest.mark.asyncio
async def test_agent_as_tool_child_inherits_root_and_user(monkeypatch):
    """子 Agent 自动继承 root_task_id 与 user_id（阶段 5.5 的明确要求）。"""
    from tests.fakes import FakeLLM

    fake_llm = FakeLLM(["好的。"])
    spec = AgentSpec(name="OrderAgent", tools=("terminate",))

    captured: dict = {}

    import app.agents.builder as builder_mod

    def _capture(sp, role="customer", llm=None):
        agent = _make_stub_agent(sp, fake_llm)
        captured["agent"] = agent
        return agent

    monkeypatch.setattr(builder_mod, "build_business_agent", _capture)

    parent = _StubParent()
    tool = AgentAsTool(spec, parent_agent=parent, llm=fake_llm)

    with execution_context(task_id="root-1", root_task_id="root-1", user_id="C1001"):
        result = await tool.run_agent("查订单")

    child = captured["agent"]
    assert child.execution.root_task_id == "root-1"
    assert child.execution.parent_task_id == "parent-task"
    assert child.trace.parent_task_id == "parent-task"
    assert child.execution.user_id == "C1001"
    assert result.root_task_id == "root-1"


@pytest.mark.asyncio
async def test_agent_as_tool_contextvar_restored_after_run(monkeypatch):
    """子级写 ContextVar 不能污染父级作用域。"""
    from tests.fakes import FakeLLM

    fake_llm = FakeLLM(["好的。"])
    spec = AgentSpec(name="OrderAgent", tools=("terminate",))

    import app.agents.builder as builder_mod

    monkeypatch.setattr(
        builder_mod, "build_business_agent",
        lambda sp, role="customer", llm=None: _make_stub_agent(sp, fake_llm),
    )

    parent = _StubParent()
    tool = AgentAsTool(spec, parent_agent=parent, llm=fake_llm)

    with execution_context(task_id="root-1", root_task_id="root-1", user_id="C1001"):
        await tool.run_agent("查订单")
        # 仍在父级作用域内
        assert current_task_id() == "root-1"
        assert current_root_task_id() == "root-1"
        assert current_user_id() == "C1001"


@pytest.mark.asyncio
async def test_agent_as_tool_failure_produces_failed_result(monkeypatch):
    """子 Agent 内部炸了 -> 返回 FAILED 结果，而不是把异常抛给父级。"""
    spec = AgentSpec(name="BrokenAgent", tools=("terminate",))

    import app.agents.builder as builder_mod

    def _boom(sp, role="customer", llm=None):
        raise RuntimeError("装配失败")

    monkeypatch.setattr(builder_mod, "build_business_agent", _boom)

    parent = _StubParent()
    tool = AgentAsTool(spec, parent_agent=parent)

    result = await tool.run_agent("查订单")
    assert result.status == AgentStatus.FAILED
    assert result.error_code == "AGENT_BUILD_FAILED"


def _make_stub_agent(spec, llm):
    """造一个最小的子 Agent（不依赖真实 LLM 调用链）。"""
    from app.agent.customer_service_agent import CustomerServiceAgent
    from app.tools.TerminateTool import TerminateTool
    from app.tools.tool_collection import ToolCollection

    agent = CustomerServiceAgent.__new__(CustomerServiceAgent)
    from app.agent.toolcall_agent import ToolCallAgent

    ToolCallAgent.__init__(agent, ToolCollection(TerminateTool()), llm=llm)
    agent.system_prompt = "你是测试用的子 Agent。"
    agent.next_prompt = "回答用户。"
    agent.rereading_prompt = ""
    agent.name = spec.name
    return agent


# ---------------------------------------------------------------------------
# 回归：Single Agent 路径不受影响
# ---------------------------------------------------------------------------


def test_single_agent_trace_has_no_parent_task_id():
    """Single 路径：parent_task_id 保持 None，不引入 Multi 语义。"""
    from app.agent.customer_service_agent import CustomerServiceAgent

    agent = CustomerServiceAgent.__new__(CustomerServiceAgent)
    from app.agent.toolcall_agent import ToolCallAgent
    from app.tools.tool_collection import ToolCollection

    ToolCallAgent.__init__(agent, ToolCollection())
    assert agent.trace.parent_task_id is None
    assert agent.execution.parent_task_id is None
    assert agent.execution.root_task_id == agent.execution.task_id


def test_bind_context_task_id_keeps_root_task_id_in_sync():
    """绑定新 task_id 时，root_task_id 必须跟着改。

    否则 task_id 变了、root_task_id 还指着旧值，
    这条记录在按根任务聚合时会挂到不存在的根任务下面。
    """
    from app.agent.customer_service_agent import CustomerServiceAgent

    agent = CustomerServiceAgent.__new__(CustomerServiceAgent)
    from app.agent.toolcall_agent import ToolCallAgent
    from app.tools.tool_collection import ToolCollection

    ToolCallAgent.__init__(agent, ToolCollection())

    agent.bind_context(task_id="new-task")
    assert agent.execution.task_id == "new-task"
    assert agent.execution.root_task_id == "new-task"
    assert agent.trace.root_task_id == "new-task"


def test_bind_context_task_id_keeps_explicit_root_task_id():
    """显式设置过的 root_task_id 不应被 bind_context 覆盖。"""
    from app.agent.customer_service_agent import CustomerServiceAgent

    agent = CustomerServiceAgent.__new__(CustomerServiceAgent)
    from app.agent.toolcall_agent import ToolCallAgent
    from app.tools.tool_collection import ToolCollection

    ToolCallAgent.__init__(agent, ToolCollection())
    agent.execution.root_task_id = "root-1"
    agent.trace.root_task_id = "root-1"

    agent.bind_context(task_id="child-task")
    assert agent.execution.root_task_id == "root-1"
    assert agent.trace.root_task_id == "root-1"
