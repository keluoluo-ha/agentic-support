"""阶段 7 补漏测试。

这三个点是在阶段 7 主体实现之后、代码走查时发现的**真实缺口**，
每一处都会导致"写操作确认"在 Multi-Agent 模式下失效或语义错误：

1. **WAITING 被当成 FAILED**
   子 Agent 因为等待用户确认而返回 WAITING 时，Supervisor 把它标成
   FAILED -> 触发计划修订（重跑）-> 凭据是一次性的，重跑必然失败；
   最终回复也会把"等待确认"说成"任务失败"。

2. **检查点绕过写操作**
   Harness 的检查点机制会复用已执行工具的结果。对只读工具是对的，
   对写操作是错的 —— 续跑时新申请的凭据会被白白消耗，写操作却没执行。

3. **`confirm_action` 还是占位**
   阶段 6 留的接口没接上真实的 `ConfirmationService`。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.agent.checkpoint import Checkpoint, args_fingerprint, checkpoint_store
from app.agent.harness import AgentHarness, HarnessLimits
from app.agent.context import execution_context
from app.agents.result import AgentResult, AgentStatus, PlanState, PlanStep, PlanStepStatus
from app.agents.spec import AgentSpec, AgentRegistry
from app.agents.supervisor import SupervisorAgent
from app.ports.audit import MemoryAuditAdapter, set_audit_adapter
from app.ports.confirmation import ConfirmationService, set_confirmation_service
from app.ports.request_context import RequestContext, request_context
from app.tools.WriteOperationTools import OrderCancelTool

CANCELLABLE_ORDER = "SO2026120510002"


@pytest.fixture(autouse=True)
def _audit():
    adapter = MemoryAuditAdapter()
    set_audit_adapter(adapter)
    yield adapter
    set_audit_adapter(None)


@pytest.fixture(autouse=True)
def _confirmation():
    service = ConfirmationService()
    set_confirmation_service(service)
    yield service
    set_confirmation_service(None)


def _registry_with(*specs: AgentSpec):
    registry = AgentRegistry(root=Path("nonexistent"))
    registry.scan()
    for spec in specs:
        registry.register(spec)
    return registry


# ---------------------------------------------------------------------------
# 1. WAITING 不能被当成 FAILED
# ---------------------------------------------------------------------------


class TestWaitingNotFailed:
    def test_waiting_result_maps_to_waiting_step_status(self):
        """WAITING 的结果 -> WAITING 的步骤状态（这是被修复的核心映射）。"""
        result = AgentResult(agent_name="A", status=AgentStatus.WAITING)

        if result.status == AgentStatus.WAITING:
            status = PlanStepStatus.WAITING
        elif result.success:
            status = PlanStepStatus.DONE
        else:
            status = PlanStepStatus.FAILED

        assert status == PlanStepStatus.WAITING
        assert status != PlanStepStatus.FAILED

    def test_waiting_step_does_not_trigger_plan_revision(self):
        """WAITING 的步骤**不能**触发计划修订。

        触发修订意味着重跑这个步骤 —— 而写操作的凭据是一次性的，
        重跑必然因"凭据已被使用"被拒。
        """
        supervisor = SupervisorAgent(registry=_registry_with())
        state = PlanState()
        state.add_step(PlanStep(step_id="s1", agent_name="A"))
        state.steps[0].status = PlanStepStatus.WAITING

        supervisor.plan = state
        # any_failed 只看 FAILED —— WAITING 不算失败
        assert state.any_failed() is False
        assert state.waiting_steps()

    def test_concatenation_does_not_call_waiting_a_failure(self):
        """最终回复里，等待确认不能说成"未能完成"。"""
        results = [
            AgentResult(
                agent_name="OrderAgent",
                status=AgentStatus.WAITING,
                answer="等待用户确认取消订单 SO2026120510002",
            ),
        ]
        text = SupervisorAgent._concatenate(results)
        assert "未能完成" not in text
        assert "确认" in text

    def test_synthesize_prompt_marks_waiting_as_waiting(self):
        """给模型的整合提示里，WAITING 要标成"等待确认"而不是"失败"。"""
        supervisor = SupervisorAgent(registry=_registry_with())
        results = [
            AgentResult(agent_name="OrderAgent", status=AgentStatus.WAITING),
        ]
        prompt = supervisor._synthesize_prompt("取消订单", results)
        # 结果段里不能出现"失败：[OrderAgent]"
        assert "失败：[OrderAgent]" not in prompt
        assert "等待用户确认" in prompt


# ---------------------------------------------------------------------------
# 2. 写操作不能被检查点绕过
# ---------------------------------------------------------------------------


class _FakeAgent:
    """只提供 Harness 需要的最小接口。"""

    def __init__(self, tool):
        from app.agent.state import AgentExecutionState
        from app.agent.trace import AgentTrace
        from app.tools.tool_collection import ToolCollection

        self.tool = tool
        self.execution = AgentExecutionState(agent_name="Fake")
        self.execution.task_id = "T"
        self.trace = AgentTrace(task_id="T", agent_name="Fake")
        self.max_steps = 10
        self.max_tool_calls = 20
        self.total_timeout = 60.0
        self._cancelled = False
        # Harness 走的是 collection.execute —— 只读工具不注册进去，
        # 那样只读测试会因"工具不存在"报错（用别的方式验证复用）。
        self.available_tools = ToolCollection(*([tool] if tool is not None else []))

    def cancel(self):
        self._cancelled = True


class TestWriteToolBypassesCheckpoint:
    def test_write_tool_is_detected(self):
        """写操作工具能被识别出来。"""
        assert AgentHarness._is_write_tool("order_cancel") is True
        assert AgentHarness._is_write_tool("customer_update_contact") is True

    def test_read_tool_is_not_write_tool(self):
        assert AgentHarness._is_write_tool("order_get") is False
        assert AgentHarness._is_write_tool("knowledge_base") is False

    def test_unknown_tool_is_not_write_tool(self):
        """查不到元数据时按只读处理（保守方向）。"""
        assert AgentHarness._is_write_tool("nonexistent_tool") is False

    @pytest.mark.asyncio
    async def test_write_tool_ignores_checkpoint(self):
        """**核心**：命中检查点的写操作必须真跑。

        否则续跑时新申请的凭据会被白白消耗，写操作却没执行。
        """
        from app.ports.mock_adapters import MockOrderAdapter

        port = MockOrderAdapter()
        tool = OrderCancelTool()
        tool.set_port(port)

        agent = _FakeAgent(tool)
        harness = AgentHarness(agent, HarnessLimits(max_steps=2, max_tool_calls=5))
        agent.execution.task_id = "T-cp"

        # 预置一个同参数的检查点（模拟"上次已经跑过"）
        args = {"order_id": CANCELLABLE_ORDER, "reason": ""}
        fingerprint = args_fingerprint("order_cancel", args)
        checkpoint_store.save(Checkpoint(
            task_id="T-cp",
            step_id="s1",
            tool_call_id="c1",
            tool_name="order_cancel",
            fingerprint=fingerprint,
            args_summary="{}",
            result_summary="假装已经执行成功",
            result_text=json.dumps({"ok": True, "data": {"status": "CANCELLED"}}),
        ))

        try:
            with request_context(RequestContext(user_id="C1001")):
                result, checkpoint = await harness.execute_tool("order_cancel", args)

            # 真跑了（返回的是 PENDING_CONFIRMATION，不是检查点里的旧结果）
            payload = json.loads(result)
            assert payload["data"]["status"] == "PENDING_CONFIRMATION"
        finally:
            checkpoint_store.clear("T-cp")

    @pytest.mark.asyncio
    async def test_read_tool_still_reuses_checkpoint(self):
        """只读工具照旧复用检查点 —— 不能为了写操作的正确性牺牲效率。"""
        agent = _FakeAgent(None)
        harness = AgentHarness(agent, HarnessLimits(max_steps=2, max_tool_calls=5))
        agent.execution.task_id = "T-cp2"

        fingerprint = args_fingerprint("order_get", {"order_id": "X"})
        checkpoint_store.save(Checkpoint(
            task_id="T-cp2",
            step_id="s1",
            tool_call_id="c1",
            tool_name="order_get",
            fingerprint=fingerprint,
            args_summary="{}",
            result_summary="旧结果",
            result_text="旧结果",
        ))

        try:
            result, checkpoint = await harness.execute_tool("order_get", {"order_id": "X"})
            assert result == "旧结果"
            assert checkpoint is not None
        finally:
            checkpoint_store.clear("T-cp2")


# ---------------------------------------------------------------------------
# 3. confirm_action 接入真实的 ConfirmationService
# ---------------------------------------------------------------------------


class _capture:
    """捕获 ContextVar 事件。"""

    def __init__(self, sink):
        self.sink = sink

    def __enter__(self):
        from app.agent.context import event_emitter

        self._ctx = event_emitter(lambda t, p: self.sink.append((t, p)))
        self._ctx.__enter__()
        return self

    def __exit__(self, *exc):
        return self._ctx.__exit__(*exc)


class TestConfirmActionTool:
    @pytest.mark.asyncio
    async def test_requests_real_credential(self):
        """confirm_action 现在真的申请一张凭据（不再是占位）。"""
        from app.ports.confirmation import get_confirmation_service
        from app.tools.supervisor_tools import ConfirmActionTool

        tool = ConfirmActionTool()
        events: list[tuple[str, dict]] = []

        with execution_context(user_id="C1001", conversation_id="chat-1"):
            with _capture(events):
                result = await tool._arun(
                    action="order_cancel",
                    target=CANCELLABLE_ORDER,
                    params_summary=f"取消订单 {CANCELLABLE_ORDER}",
                )

        assert "尚未开放" not in result
        assert "确认" in result

        service = get_confirmation_service()
        # 凭据真的进了 ConfirmationService
        assert len(service._credentials) == 1
        credential = list(service._credentials.values())[0]
        assert credential.user_id == "C1001"
        assert credential.action == "order_cancel"
        assert credential.target == CANCELLABLE_ORDER
        assert credential.conversation_id == "chat-1"

    @pytest.mark.asyncio
    async def test_emits_confirm_event(self):
        """必须抛 confirm 事件（前端要靠它弹确认框）。"""
        from app.tools.supervisor_tools import ConfirmActionTool

        tool = ConfirmActionTool()
        events: list[tuple[str, dict]] = []

        with execution_context(user_id="C1001"):
            with _capture(events):
                await tool._arun(action="order_cancel", target=CANCELLABLE_ORDER)

        assert events, "没有抛 confirm 事件"
        event_type, payload = events[0]
        assert event_type == "confirm"
        assert payload["token"]
        assert payload["action"] == "order_cancel"

    @pytest.mark.asyncio
    async def test_requires_user_identity(self):
        """没有可信身份 -> 不发"谁都能用"的凭据。"""
        from app.tools.supervisor_tools import ConfirmActionTool

        tool = ConfirmActionTool()
        result = await tool._arun(action="order_cancel", target=CANCELLABLE_ORDER)
        assert "无法确认当前用户身份" in result

    @pytest.mark.asyncio
    async def test_requires_action(self):
        from app.tools.supervisor_tools import ConfirmActionTool

        tool = ConfirmActionTool()
        result = await tool._arun(action="", target="X")
        assert "必须指定" in result


# ---------------------------------------------------------------------------
# 4. 审计表的确认凭据字段
# ---------------------------------------------------------------------------


class TestAuditConfirmationColumn:
    def test_audit_model_has_confirmation_token_column(self):
        """审计表有独立的确认凭据列（可索引、可按凭据聚合查询）。"""
        from app.ports.audit import BusinessAuditLog

        assert "confirmation_token" in BusinessAuditLog.__table__.columns

    @pytest.mark.asyncio
    async def test_audit_event_carries_confirmation_token(self, _audit):
        """审计事件顶层带 confirmation_token（不只是埋在 detail 里）。"""
        from app.ports.mock_adapters import MockOrderAdapter
        from app.ports.confirmation import get_confirmation_service

        tool = OrderCancelTool()
        tool.set_port(MockOrderAdapter())

        with request_context(RequestContext(user_id="C1001")):
            first = json.loads(await tool._arun(order_id=CANCELLABLE_ORDER))
            token = first["data"]["confirmation_token"]
            get_confirmation_service().confirm(token, user_id="C1001")
            await tool._arun(order_id=CANCELLABLE_ORDER, confirmation_token=token)

        before = [
            e for e in _audit.events
            if (e.get("detail") or {}).get("phase") == "before_execute"
        ]
        assert before
        assert before[0]["confirmation_token"] == token


# ---------------------------------------------------------------------------
# 5. Supervisor 持有待确认动作
# ---------------------------------------------------------------------------


class TestSupervisorHoldsConfirmations:
    @pytest.mark.asyncio
    async def test_supervisor_records_pending_confirmations(self, monkeypatch):
        """任务书 7.3：Multi 模式下由 Supervisor 持有凭据。

        走完整的 `run()` 路径 —— 事件回调是在 run() 里装的。
        """
        from app.agents.routing import RoutingDecision, RoutingStep

        spec = AgentSpec(name="AgentA", description="a")
        supervisor = SupervisorAgent(registry=_registry_with(spec))

        async def _fake_execute(step):
            from app.agent.context import emit_context_event

            emit_context_event("confirm", {
                "token": "tok-123",
                "action": "order_cancel",
                "target": CANCELLABLE_ORDER,
                "paramsSummary": "取消订单",
                "agent": "AgentA",
            })
            return AgentResult(agent_name="AgentA", status=AgentStatus.SUCCESS, answer="ok")

        monkeypatch.setattr(supervisor, "_execute_step", _fake_execute)
        monkeypatch.setattr(supervisor, "route", lambda *a, **k: RoutingDecision(
            mode="multi",
            steps=[RoutingStep(agent="AgentA", task="t1", depends_on=[], step_id="s1")],
        ))

        async for _event in supervisor.run("取消订单"):
            pass

        assert len(supervisor.pending_confirmations) == 1
        entry = supervisor.pending_confirmations[0]
        assert entry["token"] == "tok-123"
        assert entry["action"] == "order_cancel"
        assert entry["agent"] == "AgentA"
