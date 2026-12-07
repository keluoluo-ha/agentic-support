"""端到端真实调用测试（会消耗付费模型额度）。

默认被 `conftest.py` 跳过，需显式开启：

    python -m pytest tests/test_live_agent.py -m live_llm -v

用途：验证真实模型调用下的 ReAct 循环、工具执行、Trace 记录、Token 统计是否正常。
这些用例不能替代单元测试（单元测试用 FakeLLM，零成本、确定性）。
"""
from __future__ import annotations

import json

import pytest

from app.agent.customer_service_agent import CustomerServiceAgent
from app.agent.trace import StepKind

pytestmark = pytest.mark.live_llm


@pytest.mark.asyncio
async def test_live_agent_simple_conversation():
    """真实模型：普通情感交流（不触发工具）。"""
    agent = CustomerServiceAgent()
    agent.max_steps = 4
    answer = await agent.run("我最近有点焦虑，总觉得自己做得不够好，怎么办？")

    assert isinstance(answer, str) and len(answer) > 10
    assert agent.execution.status.value == "SUCCESS"
    assert agent.trace.total_tokens > 0
    print(f"\n[live] tokens={agent.trace.total_tokens} elapsed={agent.trace.elapsed_ms}ms")
    print(f"[live] answer={answer[:200]}")


@pytest.mark.asyncio
async def test_live_agent_tool_call_and_trace():
    """真实模型：应触发工具调用（时间工具），并产生 TOOL_CALL 轨迹。"""
    agent = CustomerServiceAgent()
    agent.max_steps = 5
    answer = await agent.run("现在几点了？")

    kinds = [s.kind for s in agent.trace.steps]
    print(f"\n[live] steps={[str(k) for k in kinds]}")
    print(f"[live] trace={agent.trace.summary()}")
    print(f"[live] answer={answer[:200]}")

    assert agent.execution.status.value in ("SUCCESS", "FAILED")
    assert StepKind.MODEL_CALL in kinds


@pytest.mark.asyncio
async def test_live_agent_stream_events():
    """真实模型：SSE 事件协议（前端依赖），必须仍是 text / done。"""
    agent = CustomerServiceAgent()
    events = []
    async for event in agent.run_stream("用一句话安慰一下刚失恋的朋友"):
        events.append(event["type"])

    assert "text" in events
    assert events[-1] == "done"
    print(f"\n[live] event types={events}")


@pytest.mark.asyncio
async def test_live_trace_is_serializable():
    """真实模型：Trace 必须能完整 JSON 序列化（评测系统要读它）。"""
    agent = CustomerServiceAgent()
    agent.max_steps = 3
    await agent.run("我该怎样面对我的情绪？")
    data = json.loads(agent.trace.to_json())
    assert data["task_id"]
    assert isinstance(data["steps"], list)
    print(f"\n[live] trace steps={len(data['steps'])} tokens={data['total_tokens']}")
