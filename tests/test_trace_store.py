"""第二阶段测试：轨迹持久化（需要真实 MySQL，标记为 integration）。

默认跳过，用 `python -m pytest tests/ -m integration` 开启。
"""
from __future__ import annotations

import pytest

from app.agent.state import AgentExecutionState
from app.agent.trace import AgentTrace, StepKind, StepStatus

pytestmark = pytest.mark.integration


def test_trace_store_roundtrip():
    from app.agent.trace_store import AgentTraceStore
    from app.db.session import SessionLocal, create_tables

    create_tables()

    # 固定 task_id + 先清旧数据，保证用例可重复执行（幂等）
    task_id = "test-trace-001"
    _clear(task_id)

    trace = AgentTrace(task_id=task_id)
    trace.conversation_id = "conv-1"
    trace.user_id = "user-1"
    trace.selected_skills = ["emotional_support"]
    trace.record(StepKind.MODEL_CALL, prompt_tokens=50, completion_tokens=20, total_tokens=70)
    trace.record(StepKind.TOOL_CALL, tool_name="web_search", status=StepStatus.OK, elapsed_ms=12.5)
    trace.record(StepKind.TOOL_CALL, tool_name="terminal", status=StepStatus.FAILED,
                 error_code="TOOL_PERMISSION", error_category="PERMISSION", error_message="越权")
    trace.finish("SUCCESS")

    execution = AgentExecutionState(task_id=trace.task_id)
    assert AgentTraceStore.save(trace, execution) is True

    loaded = AgentTraceStore.load(task_id)
    assert loaded is not None
    assert loaded["task_id"] == task_id
    assert loaded["status"] == "SUCCESS"
    assert loaded["total_tokens"] == 70
    assert len(loaded["steps"]) == 3
    assert loaded["selected_skills"] == ["emotional_support"]

    # 工具调用明细落库
    from sqlalchemy import text

    with SessionLocal() as db:
        rows = db.execute(
            text("SELECT tool_name, status FROM agent_tool_call WHERE task_id=:tid"),
            {"tid": task_id},
        ).fetchall()
    assert len(rows) == 2
    assert {r[0] for r in rows} == {"web_search", "terminal"}

    _clear(task_id)


def _clear(task_id: str) -> None:
    """清理测试数据，保证用例幂等。"""
    from sqlalchemy import text

    from app.db.session import SessionLocal

    with SessionLocal() as db:
        db.execute(text("DELETE FROM agent_trace WHERE task_id=:tid"), {"tid": task_id})
        db.execute(text("DELETE FROM agent_tool_call WHERE task_id=:tid"), {"tid": task_id})
        db.commit()


def test_trace_store_missing_returns_none():
    from app.agent.trace_store import AgentTraceStore

    assert AgentTraceStore.load("does-not-exist-xxx") is None
