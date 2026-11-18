"""第三阶段测试：Harness 执行控制层 + 检查点 + 任务状态。

覆盖任务书第五阶段：
- 5.1 执行控制：最大步数、最大工具调用、单工具超时、总超时、取消、异常处理；
- 5.2 执行状态持久化：创建/执行中/成功/失败/取消；
- 5.3 检查点与恢复：避免重复执行已成功的操作。
"""
from __future__ import annotations

import asyncio
import time

import pytest

from app.agent.checkpoint import Checkpoint, args_fingerprint, checkpoint_store
from app.agent.exceptions import AgentError, ToolTimeoutError
from app.agent.harness import AgentHarness, HarnessLimits, HarnessResult
from app.agent.state import ExecutionStatus
from app.agent.toolcall_agent import ToolCallAgent
from app.tools.tool_collection import ToolCollection
from tests.fakes import FakeLLM, RecordingTool


def build_agent(scripts, tools=None) -> ToolCallAgent:
    agent = ToolCallAgent(tools or ToolCollection())
    agent.llm = FakeLLM(scripts)
    agent.system_prompt = "测试"
    return agent


# ---------------------------------------------------------------------------
# 上限配置
# ---------------------------------------------------------------------------

def test_limits_validation_rejects_bad_values():
    with pytest.raises(ValueError):
        HarnessLimits(max_steps=0).validate()
    with pytest.raises(ValueError):
        HarnessLimits(tool_timeout=0).validate()
    with pytest.raises(ValueError):
        HarnessLimits(total_timeout=-1).validate()
    with pytest.raises(ValueError):
        HarnessLimits(max_tool_calls=-1).validate()


def test_harness_applies_limits_to_agent():
    agent = build_agent([])
    harness = AgentHarness(agent, HarnessLimits(max_steps=5, max_tool_calls=3, total_timeout=45))
    assert agent.max_steps == 5
    assert agent.max_tool_calls == 3
    assert agent.total_timeout == 45


# ---------------------------------------------------------------------------
# 5.1 工具超时
# ---------------------------------------------------------------------------

class SlowTool:
    """模拟耗时工具。"""

    def __init__(self, name: str = "slow_tool", delay: float = 5.0):
        self.name = name
        self.delay = delay
        self.calls = 0

    def to_param(self):
        return {"name": self.name, "description": "慢工具", "parameters": {"type": "object", "properties": {}}}

    async def ainvoke(self, tool_input):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return "完成"


def test_tool_timeout_is_enforced():
    """单次工具超时必须被 asyncio.wait_for 真正中断。"""
    tool = SlowTool(delay=5.0)
    agent = build_agent([], ToolCollection(tool))
    harness = AgentHarness(agent, HarnessLimits(tool_timeout=0.2))

    with pytest.raises(ToolTimeoutError) as exc:
        asyncio.run(harness.execute_tool("slow_tool", {}))
    assert exc.value.code == "TOOL_TIMEOUT"
    assert exc.value.recoverable is True


def test_tool_timeout_after_retry_budget_raises():
    """超时是可恢复错误，会重试；重试耗尽后抛出。"""
    tool = SlowTool(delay=1.0)
    agent = build_agent([], ToolCollection(tool))
    harness = AgentHarness(agent, HarnessLimits(tool_timeout=0.1, max_retries=1, retry_base_delay=0.01))

    with pytest.raises(ToolTimeoutError):
        asyncio.run(harness.execute_tool("slow_tool", {}))
    # 1 次首发 + 1 次重试
    assert tool.calls == 2


def test_non_recoverable_tool_error_is_not_retried():
    """参数错误不重试（重试也不会变好，只会烧钱）。"""
    tool = RecordingTool("bad_tool", raises=ValueError("参数不合法"))
    agent = build_agent([], ToolCollection(tool))
    harness = AgentHarness(agent, HarnessLimits(max_retries=3, retry_base_delay=0.01))

    with pytest.raises(AgentError) as exc:
        asyncio.run(harness.execute_tool("bad_tool", {}))
    assert exc.value.code == "TOOL_ARGUMENT"
    assert len(tool.calls) == 1


# ---------------------------------------------------------------------------
# 5.3 检查点与恢复
# ---------------------------------------------------------------------------

def test_checkpoint_is_saved_and_reused():
    """同一个工具 + 同一参数，第二次执行应复用检查点，不再产生副作用。"""
    tool = RecordingTool("write_file", result="已写入")
    agent = build_agent([], ToolCollection(tool))
    harness = AgentHarness(agent, HarnessLimits())
    agent.execution.task_id = "ckpt-task-1"
    checkpoint_store.clear("ckpt-task-1")

    text1, cp1 = asyncio.run(harness.execute_tool("write_file", {"path": "a.txt", "content": "x"}))
    assert text1 == "已写入"
    assert cp1 is not None
    assert len(tool.calls) == 1

    # 第二次：命中检查点
    text2, cp2 = asyncio.run(harness.execute_tool("write_file", {"path": "a.txt", "content": "x"}))
    assert text2 == "已写入"
    assert cp2 is not None
    assert len(tool.calls) == 1, "命中检查点时不应重复执行工具"

    checkpoint_store.clear("ckpt-task-1")


def test_different_args_do_not_share_checkpoint():
    tool = RecordingTool("write_file", result="已写入")
    agent = build_agent([], ToolCollection(tool))
    harness = AgentHarness(agent, HarnessLimits())
    agent.execution.task_id = "ckpt-task-2"
    checkpoint_store.clear("ckpt-task-2")

    asyncio.run(harness.execute_tool("write_file", {"path": "a.txt"}))
    asyncio.run(harness.execute_tool("write_file", {"path": "b.txt"}))
    assert len(tool.calls) == 2

    checkpoint_store.clear("ckpt-task-2")


def test_args_fingerprint_is_stable_and_order_insensitive():
    a = args_fingerprint("t", {"x": 1, "y": 2})
    b = args_fingerprint("t", {"y": 2, "x": 1})
    c = args_fingerprint("t", {"x": 1, "y": 3})
    assert a == b
    assert a != c
    assert args_fingerprint("u", {"x": 1}) != a


def test_checkpoint_survives_agent_restart():
    """检查点存在全局 store 里：Agent 重建后可复用，避免重复副作用。"""
    tool = RecordingTool("pdf_generate", result="/tmp/a.pdf")
    agent = build_agent([], ToolCollection(tool))
    harness = AgentHarness(agent, HarnessLimits())
    agent.execution.task_id = "ckpt-task-3"
    checkpoint_store.clear("ckpt-task-3")

    asyncio.run(harness.execute_tool("pdf_generate", {"title": "报告"}))

    # 模拟进程内 Agent 重建
    agent2 = build_agent([], ToolCollection(tool))
    harness2 = AgentHarness(agent2, HarnessLimits())
    agent2.execution.task_id = "ckpt-task-3"
    asyncio.run(harness2.execute_tool("pdf_generate", {"title": "报告"}))
    assert len(tool.calls) == 1

    checkpoint_store.clear("ckpt-task-3")


# ---------------------------------------------------------------------------
# 5.1 步数 / 工具次数上限
# ---------------------------------------------------------------------------

def test_max_steps_limit_is_enforced():
    """步数上限：达到上限后任务标记为 FAILED / AGENT_MAX_STEPS。"""
    # 每次都返回纯文本，但要求模型继续调用 —— 用工具调用把步数撑满
    tool = RecordingTool("web_search", result="ok")
    agent = build_agent([
        {"content": "", "tools": [("web_search", {"query": str(i)})]} for i in range(6)
    ], ToolCollection(tool))
    harness = AgentHarness(agent, HarnessLimits(max_steps=3))
    result = asyncio.run(harness.run("开始"))
    assert result.status != ExecutionStatus.SUCCESS
    assert result.steps <= 3
    assert result.error_code in ("AGENT_MAX_STEPS", "AGENT_MAX_TOOL_CALLS")


def test_max_tool_calls_limit_is_enforced():
    tool = RecordingTool("web_search", result="ok")
    agent = build_agent([
        {"content": "", "tools": [("web_search", {"query": "1"})]},
        {"content": "", "tools": [("web_search", {"query": "2"})]},
        {"content": "", "tools": [("web_search", {"query": "3"})]},
    ], ToolCollection(tool))
    harness = AgentHarness(agent, HarnessLimits(max_tool_calls=1))
    result = asyncio.run(harness.run("搜索"))
    assert result.status != ExecutionStatus.SUCCESS
    assert result.error_code == "AGENT_MAX_TOOL_CALLS"


# ---------------------------------------------------------------------------
# 5.1 取消
# ---------------------------------------------------------------------------

def test_harness_cancel_stops_execution():
    agent = build_agent(["一", "二", "三", "四", "五"])
    harness = AgentHarness(agent, HarnessLimits(max_steps=10))
    harness.cancel()
    result = asyncio.run(harness.run("开始"))
    assert result.status == ExecutionStatus.CANCELLED


def test_total_timeout_is_enforced():
    """总耗时上限：超时的任务应被标记为 TIMEOUT。"""
    class SlowLLM(FakeLLM):
        def ask_tool(self, messages, system_msgs=None, tools=None):
            import time as _t

            _t.sleep(1.0)
            return super().ask_tool(messages, system_msgs, tools)

        def ask_tool_with_usage(self, messages, system_msgs=None, tools=None):
            import time as _t

            _t.sleep(1.0)
            return super().ask_tool_with_usage(messages, system_msgs, tools)

    agent = build_agent(["一", "二", "三", "四", "五"])
    agent.llm = SlowLLM(["一", "二", "三", "四", "五"])
    harness = AgentHarness(agent, HarnessLimits(total_timeout=0.3, max_steps=10))
    result = asyncio.run(harness.run("开始"))
    assert result.status == ExecutionStatus.TIMEOUT
    assert result.error_code == "AGENT_TIMEOUT"


# ---------------------------------------------------------------------------
# 5.2 任务状态持久化
# ---------------------------------------------------------------------------

def test_task_store_roundtrip():
    """任务状态落库：创建 -> 更新 -> 查询。"""
    from app.agent.task_store import AgentTaskStore
    from app.db.session import SessionLocal, create_tables
    from sqlalchemy import text

    create_tables()
    task_id = "task-test-001"
    with SessionLocal() as db:
        db.execute(text("DELETE FROM agent_task WHERE task_id=:t"), {"t": task_id})
        db.commit()

    assert AgentTaskStore.create(task_id, conversation_id="c1", user_id="u1") is True
    assert AgentTaskStore.update(task_id, status="RUNNING", current_step=2) is True
    assert AgentTaskStore.update(task_id, status="SUCCESS", total_tokens=42) is True

    data = AgentTaskStore.get(task_id)
    assert data is not None
    assert data["status"] == "SUCCESS"
    assert data["total_tokens"] == 42
    assert data["current_step"] == 2

    listed = AgentTaskStore.list_tasks(user_id="u1")
    assert any(t["task_id"] == task_id for t in listed)

    with SessionLocal() as db:
        db.execute(text("DELETE FROM agent_task WHERE task_id=:t"), {"t": task_id})
        db.commit()


def test_task_store_missing_returns_none():
    from app.agent.task_store import AgentTaskStore

    assert AgentTaskStore.get("no-such-task-xxx") is None


# ---------------------------------------------------------------------------
# Harness 结果结构
# ---------------------------------------------------------------------------

def test_harness_result_carries_metrics():
    tool = RecordingTool("web_search", result="结果")
    agent = build_agent([
        {"content": "", "tools": [("web_search", {"query": "x"})]},
        "最终答案",
    ], ToolCollection(tool))
    harness = AgentHarness(agent, HarnessLimits())
    result = asyncio.run(harness.run("查一下"))

    assert isinstance(result, HarnessResult)
    assert result.status == ExecutionStatus.SUCCESS
    assert result.tool_calls == 1
    assert result.total_tokens > 0
    assert result.elapsed_ms >= 0
    assert result.trace is not None
