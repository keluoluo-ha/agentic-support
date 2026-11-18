"""第五阶段：工具审计统计（8.4）测试。"""
from __future__ import annotations

import pytest

from app.agent.state import AgentExecutionState, ToolCallRecord


def _record(name: str, status: str = "OK", elapsed: float = 100.0, code: str | None = None):
    return ToolCallRecord(
        tool_name=name,
        status=status,
        elapsed_ms=elapsed,
        error_code=code,
        error_category="RECOVERABLE" if code else None,
    )


def test_tool_audit_empty():
    state = AgentExecutionState()
    assert state.tool_audit() == {}


def test_tool_audit_counts_and_success_rate():
    state = AgentExecutionState()
    state.add_tool_call(_record("web_search", "OK", 200.0))
    state.add_tool_call(_record("web_search", "OK", 400.0))
    state.add_tool_call(_record("web_search", "FAILED", 100.0, "TOOL_NETWORK"))

    audit = state.tool_audit()
    entry = audit["web_search"]
    assert entry["calls"] == 3
    assert entry["errors"] == 1
    assert entry["success_rate"] == round(2 / 3, 4)
    assert entry["avg_ms"] == 233.33
    assert entry["max_ms"] == 400.0
    assert entry["error_codes"] == {"TOOL_NETWORK": 1}


def test_tool_audit_multiple_tools():
    state = AgentExecutionState()
    state.add_tool_call(_record("web_search", "OK", 100.0))
    state.add_tool_call(_record("knowledge_base", "FAILED", 50.0, "TOOL_TIMEOUT"))

    audit = state.tool_audit()
    assert set(audit) == {"web_search", "knowledge_base"}
    assert audit["web_search"]["success_rate"] == 1.0
    assert audit["knowledge_base"]["success_rate"] == 0.0


def test_tool_audit_error_code_distribution():
    state = AgentExecutionState()
    state.add_tool_call(_record("t", "FAILED", 10.0, "TOOL_ARGUMENT"))
    state.add_tool_call(_record("t", "FAILED", 10.0, "TOOL_ARGUMENT"))
    state.add_tool_call(_record("t", "FAILED", 10.0, "TOOL_TIMEOUT"))
    entry = state.tool_audit()["t"]
    assert entry["error_codes"] == {"TOOL_ARGUMENT": 2, "TOOL_TIMEOUT": 1}


@pytest.mark.asyncio
async def test_agent_tool_audit_populated_after_run():
    """跑一轮带工具调用的对话后，审计统计可用。"""
    from app.agent.toolcall_agent import ToolCallAgent
    from app.tools.tool_collection import ToolCollection
    from tests.fakes import FakeLLM, RecordingTool

    tool = RecordingTool("web_search", result="结果")
    agent = ToolCallAgent(ToolCollection(tool))
    agent.llm = FakeLLM([
        {"content": "", "tools": [("web_search", {"query": "x"})]},
        "完成",
    ])
    agent.system_prompt = "测试"
    await agent.run("搜一下")

    audit = agent.execution.tool_audit()
    assert "web_search" in audit
    assert audit["web_search"]["calls"] == 1
    assert audit["web_search"]["success_rate"] == 1.0
