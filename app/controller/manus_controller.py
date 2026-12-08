import json
import logging
import uuid
from typing import Any, AsyncIterator

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agent.run_state_store import run_state_store
from app.agent.customer_service_agent import CustomerServiceAgent
from app.agent.runner import AgentRunner, RunRequest, get_agent_runner
from app.agent.task_store import AgentTaskStore
from app.agent.trace_store import AgentTraceStore
from app.tools.registry import DEFAULT_ROLE, ROLE_ADMIN, ROLE_AGENT, ROLE_CUSTOMER

logger = logging.getLogger(__name__)

router = APIRouter()

# 合法角色集合（customer / agent / admin）
VALID_ROLES = (ROLE_CUSTOMER, ROLE_AGENT, ROLE_ADMIN)

# 运行模式（阶段 6）
MODE_SINGLE = "single"
MODE_MULTI = "multi"
VALID_MODES = (MODE_SINGLE, MODE_MULTI)


def normalize_role(role: str | None) -> str:
    """把外部传入的 role 归一化为合法角色。

    非法值降级为 customer —— 权限参数错误不应该让整个请求失败，
    但也绝不能因此放大权限（不会 fallback 到 admin）。

    ⚠️ 阶段 2 起，本函数**不再用于 HTTP 请求参数**（见 chat_stream 的说明）。
    仅保留给内部调用方与测试使用。
    """
    if not role:
        return DEFAULT_ROLE
    candidate = str(role).strip().lower()
    return candidate if candidate in VALID_ROLES else DEFAULT_ROLE


def normalize_mode(mode: str | None) -> str | None:
    """归一化运行模式。

    返回
        None  —— 未传（**不传时行为与改造前一致**，由 Runner 决定走哪个模式）
        "single" / "multi" —— 合法值
        ""    —— 传了非法值（调用方据此返回 400）

    未传与传错要区分，所以用 `""` 作非法值的哨兵。
    """
    if mode is None or str(mode).strip() == "":
        return None
    candidate = str(mode).strip().lower()
    return candidate if candidate in VALID_MODES else ""


class ManusReplyRequest(BaseModel):
    run_id: str = Field(alias="runId", min_length=1)
    answer: str = Field(min_length=1)
    chat_id: str | None = Field(default=None, alias="chatId")
    user_id: str | None = Field(default=None, alias="userId")
    role: str | None = Field(default=None)


class ConfirmRequest(BaseModel):
    """写操作确认（阶段 7）。"""

    # 用户 ID —— 确认凭据绑定用户，防止跨用户冒用
    user_id: str = Field(alias="userId", min_length=1)
    # 写操作的参数（必须与确认时**完全一致**，否则原确认失效）
    params: dict[str, Any] = Field(default_factory=dict)
    chat_id: str | None = Field(default=None, alias="chatId")
    run_id: str | None = Field(default=None, alias="runId")


@router.post("/ai/manus/confirm/{token}")
async def confirm(token: str, request: ConfirmRequest):
    """确认一个待执行的写操作，并携带凭据重新执行（阶段 7）。

    任务书 7.3：「通过 SSE 的 `confirm` 事件通知用户；
    新增接口 `POST /api/ai/manus/confirm/{token}`；确认后携带凭据重新执行。」

    流程
    ----
    1. 校验凭据（存在 / 未过期 / 未用过 / 是本人）；
    2. **标记已确认**（不是已消费 —— 消费发生在真正执行时）；
    3. 带上凭据重新执行对应的写操作。

    为什么第 2 步是"标记已确认"而不是"标记已消费"
    ---------------------------------------------
    执行是**另一件事**：Agent 需要拿着凭据再调一次写工具。
    如果这里就把凭据消费掉，执行时会因"已被使用"被拒。
    凭据的消费发生在**写工具真正执行**的那一刻（`consume()`）。

    安全
    ----
    - 凭据绑定 user_id —— A 的确认不能替 B 确认；
    - 凭据绑定动作与对象 —— 不能用"取消订单"的确认去退款；
    - 凭据绑定参数摘要 —— **篡改参数后原确认失效**；
    - 有效期 5 分钟 —— 过期要重新发起。
    """
    from app.ports.confirmation import (
        ConfirmationError,
        get_confirmation_service,
    )

    service = get_confirmation_service()
    try:
        credential = service.confirm(token, user_id=request.user_id)
    except ConfirmationError as exc:
        raise HTTPException(status_code=400, detail=exc.to_dict()) from exc

    logger.info(
        "write action confirmed action=%s target=%s user=%s token=%s",
        credential.action, credential.target, request.user_id, token[:8],
    )

    # 带上凭据重新执行：把凭据注入到参数里，由写工具消费
    execution = await _execute_confirmed_write(
        credential,
        request.params,
        user_id=request.user_id,
        chat_id=request.chat_id,
        run_id=request.run_id,
    )

    # **写操作被拒 -> 必须报错**，不能返回 200。
    # 写工具在凭据校验失败时返回 `ok=false`（而不是抛异常），
    # 所以这里要显式检查结果，否则前端会以为操作成功了。
    if not execution.get("ok", False):
        raise HTTPException(
            status_code=400,
            detail={
                "code": execution.get("error_code", "WRITE_REJECTED"),
                "message": execution.get("error", "写操作未能执行"),
            },
        )

    return execution


async def _execute_confirmed_write(
    credential: Any,
    params: dict[str, Any],
    *,
    user_id: str,
    chat_id: str | None,
    run_id: str | None,
) -> dict[str, Any]:
    """带凭据重新执行写操作。

    直接调写工具（而不是让模型再"翻译"一遍参数）——
    用户确认的就是这些参数，让模型再翻译一次反而多一次出错机会。

    但**必须注入可信的 RequestContext** —— 写工具的归属校验
    （"这是你的订单吗"）完全依赖它，不能靠模型传的参数。
    """
    from app.agent.context import execution_context

    action = credential.action
    payload = dict(params or {})
    payload["confirmation_token"] = credential.token

    tool = _build_write_tool(action)
    if tool is None:
        raise HTTPException(status_code=400, detail=f"未知的写操作：{action}")

    with execution_context(
        task_id=run_id or credential.task_id,
        user_id=user_id,
        conversation_id=chat_id or credential.conversation_id,
        root_task_id=credential.root_task_id,
        agent_name="ConfirmationService",
    ):
        from app.ports.request_context import request_context

        with request_context(_context_for(user_id, run_id, chat_id, credential)):
            result = await tool.ainvoke(payload)

    # 解析写工具的统一返回格式，识别"执行被拒"
    parsed: dict[str, Any] = {}
    try:
        parsed = json.loads(result) if isinstance(result, str) else {}
    except (ValueError, TypeError):
        parsed = {}

    return {
        "status": "EXECUTED" if parsed.get("ok") else "REJECTED",
        "ok": bool(parsed.get("ok")),
        "action": action,
        "target": credential.target,
        "confirmationToken": credential.token,
        "error": parsed.get("error"),
        "error_code": parsed.get("error_code"),
        "result": parsed if parsed else result,
    }


def _build_write_tool(action: str):
    """按动作名构造写操作工具实例。"""
    from app.agent.factory import TOOL_FACTORIES, _instantiate

    dotted = TOOL_FACTORIES.get(action)
    if dotted is None:
        return None
    try:
        return _instantiate(dotted)
    except Exception:
        logger.exception("build write tool failed action=%s", action)
        return None


def _context_for(
    user_id: str, run_id: str | None, chat_id: str | None, credential: Any
):
    """构造可信请求上下文（写操作的归属校验依赖它）。"""
    from app.ports.request_context import RequestContext

    return RequestContext(
        user_id=user_id,
        role=DEFAULT_ROLE,
        conversation_id=chat_id or credential.conversation_id,
        task_id=run_id or credential.task_id,
        root_task_id=credential.root_task_id,
    )


@router.get("/ai/manus/chat")
async def chat_stream(
    message: str,
    chatId: str = None,
    runId: str = None,
    replyType: str = None,
    userId: str = None,
    role: str = None,
    mode: str = None,
):
    """SSE 流式对话。

    对外事件协议保持不变（前端 ai-love-uniapp 依赖）：
          data: <文本增量>
      event: ask_human / data: {...}
      event: done / data: {...}

    阶段 2 安全修复：**不再信任请求参数 `role`**
    ------------------------------------------------
    改造前 ``?role=admin`` 会直接拿到 admin 工具集 —— 客户端可以自行
    声明自己的权限，这等于没有权限控制。

    鉴权接入前，所有外部请求一律按**最低权限**（customer）执行：
    只读咨询，不能写文件、不能生成 PDF。

    需要更高权限的调用方（内部服务、客服坐席工作台）走进程内调用，
    直接给 AgentRunner 传 ``role=``，不经过 HTTP 查询参数。

    ``role`` 参数保留在签名里是为了**不破坏前端**（前端仍在传），
    但它的值会被忽略 —— 记录一条 warning 便于发现异常调用。

    阶段 6 新增 ``mode`` 参数
    ------------------------
    ``mode=single``（默认）/ ``mode=multi``。

    **不传时行为与改造前完全一致**（single）—— 前端不改代码即可。
    ``mode=multi`` 走 Supervisor 调度，并新增两类 SSE 事件：
    ``plan``（计划）与 ``agent``（子 Agent 完成）。
    """
    if role and normalize_role(role) != DEFAULT_ROLE:
        logger.warning(
            "ignoring untrusted role parameter role=%s (forced to %s)", role, DEFAULT_ROLE
        )

    normalized_mode = normalize_mode(mode)
    if normalized_mode == "":
        raise HTTPException(status_code=400, detail="mode 只能是 single 或 multi")

    runner = get_agent_runner()
    request = RunRequest(
        message=message,
        conversation_id=chatId,
        user_id=userId,
        run_id=runId or str(uuid.uuid4()),
        role=DEFAULT_ROLE,  # 固定最低权限
        mode=normalized_mode,
    )

    async def event_generator() -> AsyncIterator[str]:
        # 遍历 Runner 产出的事件，逐条转成 SSE 推给前端
        try:
            async for ev in runner.run_stream(request):
                if ev["type"] == "text":
                    yield f"data: {ev['content']}\n\n"
                elif ev["type"] == "ask_human":
                    ask_event = {"runId": request.run_id, "chatId": chatId, **ev["data"]}
                    yield f"event: ask_human\ndata: {json.dumps(ask_event, ensure_ascii=False)}\n\n"
                elif ev["type"] == "done":
                    yield f"event: done\ndata: {json.dumps({'status': 'FINISHED'})}\n\n"
                # --- 阶段 6：Multi 模式新增事件 ---
                elif ev["type"] == "plan":
                    plan_event = {"runId": request.run_id, "chatId": chatId, **ev["data"]}
                    yield f"event: plan\ndata: {json.dumps(plan_event, ensure_ascii=False)}\n\n"
                elif ev["type"] == "agent":
                    agent_event = {"runId": request.run_id, "chatId": chatId, **ev["data"]}
                    yield f"event: agent\ndata: {json.dumps(agent_event, ensure_ascii=False)}\n\n"
                # --- 阶段 7：写操作确认事件 ---
                elif ev["type"] == "confirm":
                    confirm_event = {"runId": request.run_id, "chatId": chatId, **ev["data"]}
                    yield f"event: confirm\ndata: {json.dumps(confirm_event, ensure_ascii=False)}\n\n"
        except Exception as exc:  # pragma: no cover - 兜底
            logger.exception("chat stream failed run_id=%s", request.run_id)
            detail = json.dumps({"detail": str(exc)}, ensure_ascii=False)
            yield f"event: error\ndata: {detail}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/ai/manus/reply")
async def reply(request: ManusReplyRequest):
    """ask_human 的续跑接口：用户回答后带着原上下文继续。

    阶段 2：同样**不信任**请求里的 `role`，固定最低权限。
    """
    if run_state_store.get(request.run_id) is None:
        raise HTTPException(status_code=404, detail="runId不存在或已过期")

    if request.role and normalize_role(request.role) != DEFAULT_ROLE:
        logger.warning(
            "ignoring untrusted role parameter role=%s (forced to %s)",
            request.role,
            DEFAULT_ROLE,
        )

    agent = CustomerServiceAgent(role=DEFAULT_ROLE)
    agent.bind_context(
        conversation_id=request.chat_id, user_id=request.user_id, task_id=request.run_id
    )

    from app.agent.harness import AgentHarness
    from app.agent.runner import DEFAULT_LIMITS

    harness = AgentHarness(agent, DEFAULT_LIMITS)
    agent.attach_harness(harness)
    runner = get_agent_runner()
    runner.register_active(request.run_id, harness)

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
            runner.unregister_active(request.run_id)
            runner.persist_trace(agent)
            runner.persist_task(agent, str(agent.execution.status))

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/ai/manus/cancel/{run_id}")
async def cancel_run(run_id: str):
    """主动终止一个正在执行的任务（第五阶段 5.1「任务取消」）。"""
    runner = get_agent_runner()
    if not runner.cancel(run_id):
        raise HTTPException(status_code=404, detail="任务不存在或已结束")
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