import json
import logging
import uuid
from typing import Any, AsyncIterator

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agent.harness import AgentHarness, HarnessLimits
from app.agent.run_state_store import run_state_store
from app.agent.customer_service_agent import CustomerServiceAgent
from app.agent.task_store import AgentTaskStore
from app.agent.trace_store import AgentTraceStore
from app.tools.registry import DEFAULT_ROLE, ROLE_ADMIN, ROLE_AGENT, ROLE_CUSTOMER

logger = logging.getLogger(__name__)

router = APIRouter()

# 合法角色集合（customer / agent / admin）
VALID_ROLES = (ROLE_CUSTOMER, ROLE_AGENT, ROLE_ADMIN)


def normalize_role(role: str | None) -> str:
    """把外部传入的 role 归一化为合法角色。

    非法值降级为 customer —— 权限参数错误不应该让整个请求失败，
    但也绝不能因此放大权限（不会 fallback 到 admin）。
    """
    if not role:
        return DEFAULT_ROLE
    candidate = str(role).strip().lower()
    return candidate if candidate in VALID_ROLES else DEFAULT_ROLE


# 执行上限：集中在这里，便于统一调参
DEFAULT_LIMITS = HarnessLimits(
    max_steps=10,
    max_tool_calls=20,
    tool_timeout=30.0,
    total_timeout=120.0,
)


class ManusReplyRequest(BaseModel):
    run_id: str = Field(alias="runId", min_length=1)
    answer: str = Field(min_length=1)
    chat_id: str | None = Field(default=None, alias="chatId")
    user_id: str | None = Field(default=None, alias="userId")
    role: str | None = Field(default=None)


# 活跃任务句柄：用于支持「用户主动终止」（进程内；多副本部署需换 Redis）
_ACTIVE: dict[str, AgentHarness] = {}


def _persist_trace(agent: CustomerServiceAgent) -> None:
    """把执行轨迹落库（best-effort，失败不影响返回）。"""
    try:
        AgentTraceStore.save(agent.trace, agent.execution)
    except Exception:  # pragma: no cover
        logger.exception("persist trace failed task_id=%s", agent.trace.task_id)


def _persist_task(agent: CustomerServiceAgent, status: str) -> None:
    """把任务状态落库（best-effort）。"""
    try:
        AgentTaskStore.update(
            agent.execution.task_id,
            status=status,
            current_step=agent.execution.current_step,
            total_tokens=agent.execution.total_tokens,
            elapsed_ms=agent.execution.elapsed_ms,
            error_code=agent.execution.error_code,
            error_message=agent.execution.error_message,
            result_summary=(agent.execution.final_result or "")[:500] or None,
        )
    except Exception:  # pragma: no cover
        logger.exception("persist task failed task_id=%s", agent.execution.task_id)


def _persist_memory(agent: CustomerServiceAgent) -> None:
    """把本次会话的结论写回长期记忆（第六阶段 5.2，best-effort）。

    写回内容：
    - 情景记忆：本次对话的最终回复摘要；
    - 语义事实：从本次对话里抽取的稳定事实（如职业、伴侣状态）。

    摘要用最终回复的前 500 字（不引入额外的 LLM 摘要调用 ——
    真实调用有成本且当前 DashScope 账期不稳定，规则版足够可靠）。
    """
    user_id = agent.execution.user_id
    conversation_id = agent.execution.conversation_id
    if not user_id:
        return

    result = (agent.execution.final_result or "").strip()
    if not result:
        return

    try:
        agent.memory_manager.persist_session(
            user_id,
            conversation_id,
            summary=result[:500],
            task_id=agent.execution.task_id,
            topics=[s.name for s in agent.execution.loaded_skills] or None,
            importance=4 if agent.execution.tool_call_count else 3,
        )
    except Exception:  # pragma: no cover
        logger.exception("persist long-term memory failed user_id=%s", user_id)


@router.get("/ai/manus/chat")
async def chat_stream(
    message: str,
    chatId: str = None,
    runId: str = None,
    replyType: str = None,
    userId: str = None,
    role: str = None,
):
    """SSE 流式对话。

    对外事件协议保持不变（前端 ai-love-uniapp 依赖）：
      data: <文本增量>
      event: ask_human / data: {...}
      event: done / data: {...}

    `role` 决定会话可用的工具集合（权限控制）：
      customer 默认，只读咨询（不能写文件、不能生成 PDF）
      agent    客服坐席，可写工作目录文件、可生成 PDF
      admin    管理员
    非法 role 一律降级为 customer（不因为参数错误让整个请求失败）。
    """
    agent = CustomerServiceAgent(role=normalize_role(role))
    run_id = runId or str(uuid.uuid4())
    agent.bind_context(conversation_id=chatId, user_id=userId, task_id=run_id)

    harness = AgentHarness(agent, DEFAULT_LIMITS)
    agent.attach_harness(harness)
    _ACTIVE[run_id] = harness

    AgentTaskStore.create(
        run_id,
        conversation_id=chatId,
        user_id=userId,
        agent_name=agent.name,
        status="RUNNING",
    )

    async def event_generator() -> AsyncIterator[str]:
        # 遍历 run_stream 产出的事件，逐条转成 SSE 推给前端
        try:
            async for ev in harness.run_stream(message, run_id=run_id, chat_id=chatId):
                if ev["type"] == "text":
                    yield f"data: {ev['content']}\n\n"
                elif ev["type"] == "ask_human":
                    ask_event = {"runId": run_id, "chatId": chatId, **ev["data"]}
                    yield f"event: ask_human\ndata: {json.dumps(ask_event, ensure_ascii=False)}\n\n"
                elif ev["type"] == "done":
                    yield f"event: done\ndata: {json.dumps({'status': 'FINISHED'})}\n\n"
        finally:
            # 无论正常结束、异常还是客户端断开，都落一条轨迹
            _ACTIVE.pop(run_id, None)
            _persist_trace(agent)
            _persist_task(agent, str(agent.execution.status))
            _persist_memory(agent)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/ai/manus/reply")
async def reply(request: ManusReplyRequest):
    """ask_human 的续跑接口：用户回答后带着原上下文继续。"""
    if run_state_store.get(request.run_id) is None:
        raise HTTPException(status_code=404, detail="runId不存在或已过期")
    agent = CustomerServiceAgent(role=normalize_role(request.role))
    agent.bind_context(conversation_id=request.chat_id, user_id=request.user_id, task_id=request.run_id)

    harness = AgentHarness(agent, DEFAULT_LIMITS)
    agent.attach_harness(harness)
    _ACTIVE[request.run_id] = harness

    async def event_generator() -> AsyncIterator[str]:
        try:
            async for event in agent.resume_with_human_reply(
                request.run_id, request.answer, request.chat_id
            ):
                if event["type"] == "text":
                    yield f"data: {event['content']}\n\n"
                elif event["type"] == "ask_human":
                    payload = {"runId": request.run_id, "chatId": request.chat_id, **event["data"]}
                    yield f"event: ask_human\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                elif event["type"] == "done":
                    status = "WAITING" if run_state_store.get(request.run_id) else "FINISHED"
                    yield f"event: done\ndata: {json.dumps({'status': status})}\n\n"
        except (LookupError, ValueError) as exc:
            yield f"event: error\ndata: {json.dumps({'detail': str(exc)}, ensure_ascii=False)}\n\n"
        finally:
            _ACTIVE.pop(request.run_id, None)
            _persist_trace(agent)
            _persist_task(agent, str(agent.execution.status))

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/ai/manus/cancel/{run_id}")
async def cancel_run(run_id: str):
    """主动终止一个正在执行的任务（第五阶段 5.1「任务取消」）。"""
    harness = _ACTIVE.get(run_id)
    if harness is None:
        raise HTTPException(status_code=404, detail="任务不存在或已结束")
    harness.cancel()
    AgentTaskStore.update(run_id, status="CANCELLED")
    return {"runId": run_id, "status": "CANCELLED"}


@router.get("/ai/manus/tasks")
async def list_tasks(
    limit: int = Query(default=20, ge=1, le=200),
    userId: str = Query(default=None),
):
    """列出最近的任务状态。"""
    return AgentTaskStore.list_tasks(user_id=userId, limit=limit)


@router.get("/ai/manus/tasks/{task_id}")
async def get_task(task_id: str):
    """查询单个任务的状态。"""
    data: Any = AgentTaskStore.get(task_id)
    if data is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return data


@router.get("/ai/manus/traces/{task_id}")
async def get_trace(task_id: str):
    """按 task_id 查询一次执行的完整轨迹（可观测性入口）。"""
    data: Any = AgentTraceStore.load(task_id)
    if data is None:
        raise HTTPException(status_code=404, detail="轨迹不存在")
    return data


@router.get("/ai/manus/traces")
async def list_traces(
    limit: int = Query(default=20, ge=1, le=200),
    userId: str = Query(default=None),
):
    """列出最近的执行轨迹摘要。"""
    from sqlalchemy import select

    from app.agent.trace_store import AgentTraceRecord
    from app.db.session import SessionLocal

    try:
        with SessionLocal() as db:
            stmt = select(AgentTraceRecord).order_by(AgentTraceRecord.id.desc()).limit(limit)
            if userId:
                stmt = stmt.where(AgentTraceRecord.user_id == userId)
            rows = db.scalars(stmt).all()
            return [
                {
                    "taskId": row.task_id,
                    "conversationId": row.conversation_id,
                    "userId": row.user_id,
                    "agentName": row.agent_name,
                    "status": row.status,
                    "skillNames": row.skill_names,
                    "stepCount": row.step_count,
                    "toolCallCount": row.tool_call_count,
                    "toolErrorCount": row.tool_error_count,
                    "totalTokens": row.total_tokens,
                    "elapsedMs": row.elapsed_ms,
                    "errorCode": row.error_code,
                    "createdAt": row.created_at.isoformat() if row.created_at else None,
                }
                for row in rows
            ]
    except Exception as exc:
        logger.exception("list traces failed")
        raise HTTPException(status_code=500, detail="查询轨迹列表失败") from exc
