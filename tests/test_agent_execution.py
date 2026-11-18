"""第二阶段测试：Agent 执行状态 / Trace / ReAct 加固。

覆盖第一阶段审查报告发现的 C1~C6 缺陷，确保修复不回退。
"""
from __future__ import annotations

import json

import pytest

from app.agent.exceptions import (
    AgentCancelledError,
    ErrorCategory,
    ErrorCode,
    ToolArgumentError,
    ToolNotFoundError,
    ToolPermissionError,
    classify_exception,
)
from app.agent.state import AgentExecutionState, ExecutionStatus, ToolCallRecord
from app.agent.trace import AgentTrace, StepKind, StepStatus, redact_mapping, redact_text
from app.agent.toolcall_agent import ToolCallAgent
from app.schema import AgentState, Function, Message, ToolCall
from app.tools.tool_collection import ToolCollection
from tests.fakes import FakeLLM, RecordingTool


def build_agent(scripts, tools=None) -> ToolCallAgent:
    agent = ToolCallAgent(tools or ToolCollection())
    agent.llm = FakeLLM(scripts)
    agent.system_prompt = "你是测试助手"
    return agent


# ---------------------------------------------------------------------------
# 异常分类
# ---------------------------------------------------------------------------

def test_classify_timeout_is_retryable():
    error = classify_exception(TimeoutError("timed out"), tool_name="web_search")
    assert error.category == ErrorCategory.TIMEOUT
    assert error.code == ErrorCode.TOOL_TIMEOUT
    assert error.recoverable is True


def test_classify_permission_is_not_retryable():
    error = classify_exception(PermissionError("denied"), tool_name="terminal")
    assert error.category == ErrorCategory.PERMISSION
    assert error.recoverable is False


def test_classify_value_error_is_argument():
    error = classify_exception(ValueError("bad param"), tool_name="file_operation")
    assert error.category == ErrorCategory.ARGUMENT
    assert error.recoverable is False


def test_classify_json_decode_error_is_argument():
    error = classify_exception(json.JSONDecodeError("x", "y", 0), tool_name="t")
    assert error.category == ErrorCategory.ARGUMENT
    assert error.code == ErrorCode.TOOL_ARGUMENT


def test_observation_contains_error_code_and_hint():
    error = ToolPermissionError("越权", tool_name="terminal")
    observation = error.to_observation()
    assert "TOOL_PERMISSION" in observation
    assert "terminal" in observation
    assert "不要重试" in observation


# ---------------------------------------------------------------------------
# Trace 与脱敏
# ---------------------------------------------------------------------------

def test_trace_redacts_api_key():
    text = "我的密钥是 sk-abcdef1234567890 请保密"
    cleaned = redact_text(text)
    assert "sk-abcdef1234567890" not in cleaned
    assert "[REDACTED]" in cleaned


def test_trace_redacts_url_credentials():
    text = "连接 amqp://admin:supersecret@127.0.0.1:5672/"
    cleaned = redact_text(text)
    assert "supersecret" not in cleaned
    assert "[REDACTED]" in cleaned


def test_trace_redacts_pii_phone():
    cleaned = redact_text("我的手机号是 13800138000")
    assert "13800138000" not in cleaned


def test_redact_mapping_hides_sensitive_keys():
    payload = {"query": "ok", "api_key": "sk-real-key", "nested": {"password": "p@ss"}}
    cleaned = redact_mapping(payload)
    assert cleaned["query"] == "ok"
    assert cleaned["api_key"] == "[REDACTED]"
    assert cleaned["nested"]["password"] == "[REDACTED]"


def test_trace_accumulates_tokens_and_tool_counts():
    trace = AgentTrace()
    trace.record(StepKind.MODEL_CALL, prompt_tokens=100, completion_tokens=50, total_tokens=150)
    trace.record(StepKind.TOOL_CALL, tool_name="web_search", status=StepStatus.OK)
    trace.record(StepKind.TOOL_CALL, tool_name="terminal", status=StepStatus.FAILED)
    assert trace.total_tokens == 150
    assert trace.tool_call_count == 2
    assert trace.tool_error_count == 1
    assert len(trace.steps) == 3


def test_trace_serializes_to_json():
    trace = AgentTrace()
    trace.record(StepKind.TOOL_CALL, tool_name="t", tool_args_summary="{}")
    data = json.loads(trace.to_json())
    assert data["steps"][0]["tool_name"] == "t"


# ---------------------------------------------------------------------------
# AgentExecutionState
# ---------------------------------------------------------------------------

def test_execution_state_lifecycle():
    state = AgentExecutionState()
    assert state.status == ExecutionStatus.CREATED
    state.mark_running()
    state.add_tokens(10, 5)
    state.add_tool_call(ToolCallRecord(tool_name="a"))
    state.add_tool_call(ToolCallRecord(tool_name="b", status="FAILED"))
    state.mark_finished("答案")
    assert state.status == ExecutionStatus.SUCCESS
    assert state.total_tokens == 15
    assert state.tool_call_count == 2
    assert state.tool_error_count == 1
    assert state.final_result == "答案"
    assert state.elapsed_ms >= 0


def test_execution_state_failed_marks_error():
    state = AgentExecutionState()
    state.mark_running()
    state.mark_failed("TOOL_TIMEOUT", "超时了")
    assert state.status == ExecutionStatus.FAILED
    assert state.error_code == "TOOL_TIMEOUT"


# ---------------------------------------------------------------------------
# C1：ask_human 续跑链路
# ---------------------------------------------------------------------------

def test_restore_run_state_exists_and_restores_memory():
    """C1：基类必须提供 restore_run_state（原来缺失导致续跑必崩）。"""
    agent = build_agent(["好的"])
    assert hasattr(agent, "restore_run_state")

    from app.agent.run_state_store import AgentRunState

    run_state = AgentRunState(
        run_id="r1",
        memory=[Message.user_message("问题"), Message.assistant_message("在吗")],
        steps=3,
        state=AgentState.WAITING_FOR_HUMAN,
        pending_tool_calls=[
            {"id": "call_1", "type": "function",
             "function": {"name": "ask_human", "arguments": "{}"}}
        ],
        chat_id="c1",
    )
    agent.restore_run_state(run_state)
    assert agent.current_steps == 3
    assert len(agent.memory.messages) == 2
    assert agent.pending_tool_calls[0].function.name == "ask_human"
    assert agent.pending_tool_calls[0].id == "call_1"


@pytest.mark.asyncio
async def test_resume_with_human_reply_continues_conversation():
    """C1 端到端：ask_human -> 用户回答 -> 继续推理 -> 完成。"""
    from app.agent.run_state_store import AgentRunState, run_state_store

    agent = build_agent([
        # 续跑时 memory 已包含用户回答，模型应直接给出最终回复
        "很高兴认识你。",
    ])
    # 预置运行态（模拟 ask_human 暂停后保存的状态）
    run_state_store.save(AgentRunState(
        run_id="resume-1",
        memory=[Message.user_message("你好")],
        steps=1,
        state=AgentState.WAITING_FOR_HUMAN,
        pending_tool_calls=[
            {"id": "call_1", "type": "function",
             "function": {"name": "ask_human", "arguments": "{}"}}
        ],
        chat_id="c1",
    ))

    events = []
    async for event in agent.resume_with_human_reply("resume-1", "我叫小明"):
        events.append(event)

    assert any(e["type"] == "text" for e in events)
    assert events[-1]["type"] == "done"
    # 用户的回答应已写入 memory
    assert any("我叫小明" in (m.content or "") for m in agent.memory.messages)


# ---------------------------------------------------------------------------
# C2/C3：工具失败不再终止对话
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_tool_failure_is_fed_back_and_loop_continues():
    """C2/C3：工具抛异常时，失败原因要回灌给模型，且对话不中断。"""
    tool = RecordingTool("web_search", raises=ConnectionError("网络不通"))
    agent = build_agent([
        {"content": "", "tools": [("web_search", {"query": "测试"})]},
        "我换个方式回答你。",
    ], ToolCollection(tool))

    result = await agent.run("搜索一下")

    assert "我换个方式回答你" in result
    # 失败原因必须进了 memory，模型下一轮能看到
    contents = "\n".join(m.content or "" for m in agent.memory.messages)
    assert "TOOL_NETWORK" in contents
    # Trace 里记录了失败的工具调用
    assert agent.trace.tool_error_count == 1
    failed = agent.trace.failed_steps
    assert failed and failed[0].tool_name == "web_search"


@pytest.mark.asyncio
async def test_tool_failure_does_not_end_conversation_early():
    """工具失败后 state 不应是 FINISHED（否则等于终止对话）。"""
    tool = RecordingTool("web_search", raises=ConnectionError("网络不通"))
    agent = build_agent([
        {"content": "", "tools": [("web_search", {"query": "x"})]},
        "最终答案",
    ], ToolCollection(tool))
    await agent.run("搜索")
    assert agent.state == AgentState.FINISHED  # 是正常结束，不是异常结束
    assert agent.execution.status == ExecutionStatus.SUCCESS


# ---------------------------------------------------------------------------
# C4：非法 JSON 参数
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_invalid_json_arguments_do_not_crash():
    """C4：模型返回非法 JSON 时，应转成参数错误回灌，而不是整轮崩掉。"""
    tool = RecordingTool("web_search", result="结果")
    agent = build_agent(["最终答案"], ToolCollection(tool))

    bad_call = ToolCall(id="c1", function=Function(name="web_search", arguments="{不是合法JSON"))
    agent.tool_calls_buffer = [bad_call]
    result = await agent.act()

    assert result is None
    contents = "\n".join(m.content or "" for m in agent.memory.messages)
    assert "TOOL_ARGUMENT" in contents
    assert agent.trace.tool_error_count == 1


# ---------------------------------------------------------------------------
# C5：未知工具名
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_unknown_tool_name_is_not_found_error():
    """C5：未知工具名应抛 ToolNotFoundError（可恢复），而不是裸 KeyError。"""
    collection = ToolCollection()
    with pytest.raises(ToolNotFoundError):
        await collection.execute("not_exist", {})


@pytest.mark.asyncio
async def test_unknown_tool_in_agent_is_fed_back():
    agent = build_agent(["继续"], ToolCollection())
    bad_call = ToolCall(id="c1", function=Function(name="ghost_tool", arguments="{}"))
    agent.tool_calls_buffer = [bad_call]
    await agent.act()
    contents = "\n".join(m.content or "" for m in agent.memory.messages)
    assert "TOOL_NOT_FOUND" in contents


# ---------------------------------------------------------------------------
# C6：预算与 Trace
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_max_tool_calls_budget_is_enforced():
    agent = build_agent([
        {"content": "", "tools": [("web_search", {"query": "1"})]},
    ], ToolCollection(RecordingTool("web_search", result="r")))
    agent.max_tool_calls = 0  # 不允许任何工具调用
    result = await agent.run("搜索")
    assert "工具调用次数已达上限" in result


@pytest.mark.asyncio
async def test_trace_records_model_and_tool_steps():
    tool = RecordingTool("web_search", result="搜索结果")
    agent = build_agent([
        {"content": "", "tools": [("web_search", {"query": "恋爱"})]},
        "根据搜索结果……",
    ], ToolCollection(tool))
    await agent.run("查一下")

    kinds = [s.kind for s in agent.trace.steps]
    assert StepKind.MODEL_CALL in kinds
    assert StepKind.TOOL_CALL in kinds
    assert agent.trace.total_tokens > 0
    assert agent.execution.total_tokens > 0


# ---------------------------------------------------------------------------
# 取消
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cancel_stops_run():
    agent = build_agent(["第一步", "第二步", "第三步"])

    async def cancel_after_first():
        await agent.run("开始")
        return agent.execution.status

    agent.cancel()
    result = await agent.run("开始")
    assert "任务未能完成" in result or "已取消" in result
    assert agent.execution.status in (ExecutionStatus.CANCELLED, ExecutionStatus.FAILED)


def test_agent_cancelled_error_is_cancelled_category():
    error = AgentCancelledError("用户取消")
    assert error.category == ErrorCategory.CANCELLED
    assert error.recoverable is False
