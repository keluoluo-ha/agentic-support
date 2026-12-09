import json
import logging
import uuid
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.agent.run_state_store import run_state_store
from app.agent.customer_service_agent import CustomerServiceAgent
from app.agent.runner import AgentRunner, RunRequest, get_agent_runner
from app.agent.task_store import AgentTaskStore
from app.agent.trace_store import AgentTraceStore
from app.auth import Principal, get_principal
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
    """ask_human 的续跑请求。

    阶段 10.1：**不再有 `userId` / `role` 字段** ——
    身份来自鉴权上下文（`Authorization` 头），不是客户端自报的。

    留着这两个字段等于留一个越权口子：
    客户端可以自称任何用户，续跑时就会加载到别人的上下文。
    """

    run_id: str = Field(alias="runId", min_length=1)
    answer: str = Field(min_length=1)
    chat_id: str | None = Field(default=None, alias="chatId")


class ConfirmRequest(BaseModel):
    """写操作确认（阶段 7 + 阶段 10.1）。"""

    # 阶段 10.1：**不再有 `userId` 字段**。
    #
    # 原来这里是客户端自称的用户 ID，而 `ConfirmationService.consume()`
    # 的"绑定本人"校验拿它比对 —— 没有鉴权的前提下，
    # 任何人都能拿别人的 token 来确认写操作。跨用户冒用防护形同虚设。
    #
    # 现在用户 ID 来自鉴权上下文，是**可信**的。
    # 写操作的参数（必须与确认时**完全一致**，否则原确认失效）
    params: dict[str, Any] = Field(default_factory=dict)
    chat_id: str | None = Field(default=None, alias="chatId")
    run_id: str | None = Field(default=None, alias="runId")


@router.post("/ai/manus/confirm/{token}")
async def confirm(
    token: str,
    request: ConfirmRequest,
    principal: Principal = Depends(get_principal),
):
    """确认一个待执行的写操作，并携带凭据重新执行（阶段 7 + 10.1）。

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
      阶段 10.1 起，这个 user_id 来自**鉴权上下文**而不是客户端自报；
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
        credential = service.confirm(token, user_id=principal.user_id)
    except ConfirmationError as exc:
        raise HTTPException(status_code=400, detail=exc.to_dict()) from exc

    logger.info(
        "write action confirmed action=%s target=%s user=%s token=%s",
        credential.action, credential.target, principal.user_id, token[:8],
    )

    # 阶段 10.x：确认动作本身也要有审计记录
    _audit_confirm(principal, credential)

    # 带上凭据重新执行：把凭据注入到参数里，由写工具消费
    execution = await _execute_confirmed_write(
        credential,
        request.params,
        user_id=principal.user_id,
        role=principal.role,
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
    role: str = DEFAULT_ROLE,
    chat_id: str | None = None,
    run_id: str | None = None,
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

        with request_context(
            _context_for(user_id, role, run_id, chat_id, credential)
        ):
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
    user_id: str,
    role: str,
    run_id: str | None,
    chat_id: str | None,
    credential: Any,
):
    """构造可信请求上下文（写操作的归属校验依赖它）。"""
    from app.ports.request_context import RequestContext

    return RequestContext(
        user_id=user_id,
        role=role or DEFAULT_ROLE,
        conversation_id=chat_id or credential.conversation_id,
        task_id=run_id or credential.task_id,
        root_task_id=credential.root_task_id,
    )


def _audit_confirm(principal: Principal, credential: Any) -> None:
    """把"确认写操作"这个动作记进审计日志（阶段 10.x）。

    为什么确认动作本身也要审计
    --------------------------
    写操作的**执行**有审计（`WriteOperationTools._audit_before_execute`），
    但**确认**这个动作原先只有一条 `logger.info`。

    这两者是不同的审计事实：
    - 执行审计回答"这笔业务操作做了什么"；
    - 确认审计回答"**谁**点了确认"。

    少了后者，"用户点了确认"这件事在审计链里就断了 ——
    而写操作的合法性恰恰建立在确认之上。
    """
    try:
        from app.ports.audit import get_audit_adapter

        get_audit_adapter().record(
            {
                "user_id": principal.user_id,
                "role": principal.role,
                "tool_name": "confirm_action",
                "action": credential.action,
                "target": credential.target,
                "ok": True,
                "confirmation_token": credential.token,
                "task_id": credential.task_id,
                "root_task_id": credential.root_task_id,
                "conversation_id": credential.conversation_id,
                "detail": {"authType": principal.auth_type},
            }
        )
    except Exception:  # pragma: no cover - 审计失败不阻断主流程
        logger.exception("audit confirm action failed")


def _audit_cancel(
    principal: Principal, run_id: str, cancelled_locally: bool
) -> None:
    """把"取消任务"这个动作记进审计日志（阶段 10.x）。

    取消也是**状态变更** —— 任务中途被掐掉，
    事后必须能查清"是谁在什么时候取消的"。
    """
    try:
        from app.ports.audit import get_audit_adapter

        get_audit_adapter().record(
            {
                "user_id": principal.user_id,
                "role": principal.role,
                "tool_name": "cancel_run",
                "action": "cancel",
                "target": run_id,
                "ok": True,
                "task_id": run_id,
                "detail": {"cancelledLocally": cancelled_locally},
            }
        )
    except Exception:  # pragma: no cover - 审计失败不阻断主流程
        logger.exception("audit cancel run failed")


@router.get("/ai/manus/chat")
async def chat_stream(
    message: str,
    chatId: str = None,
    runId: str = None,
    replyType: str = None,
    mode: str = None,
    principal: Principal = Depends(get_principal),
):
    """SSE 流式对话。

    对外事件协议保持不变（前端 ai-love-uniapp 依赖）：
        data: <文本增量>
        event: ask_human / data: {...}
        event: done / data: {...}

    阶段 10.1：**身份来自鉴权上下文，不再接受客户端传入**。

    改造前 ``?userId=...&role=admin`` 直接决定这次请求以谁的身份、
    什么权限执行 —— 客户端可以自行声明自己的权限，
    这等于没有权限控制（`?role=admin` 直接拿到 admin 工具集）。

    现在 `userId` / `role` 都取自 `Authorization` 头解析出的 `Principal`：
    - `userId` -> `principal.user_id`
    - `role`  -> `principal.role`

    角色**不再固定为 customer** —— token 里是什么角色就是什么角色
    （非法角色降级为 customer，绝不放大权限）。

    阶段 6 新增 ``mode`` 参数
    ------------------------
    ``mode=single``（默认）/ ``mode=multi``。

    **不传时行为与改造前完全一致**（single）—— 前端不改代码即可。
    ``mode=multi`` 走 Supervisor 调度，并新增两类 SSE 事件：
    ``plan``（计划）与 ``agent``（子 Agent 完成）。
    """
    normalized_mode = normalize_mode(mode)
    if normalized_mode == "":
        raise HTTPException(status_code=400, detail="mode 只能是 single 或 multi")

    runner = get_agent_runner()
    request = RunRequest(
        message=message,
        conversation_id=chatId,
        user_id=principal.user_id,
        run_id=runId or str(uuid.uuid4()),
        role=principal.role,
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
async def reply(
    request: ManusReplyRequest,
    principal: Principal = Depends(get_principal),
):
    """ask_human 的续跑接口：用户回答后带着原上下文继续。

    阶段 10.1：身份来自鉴权上下文（不再有 `userId` / `role` 字段）。
    """
    if run_state_store.get(request.run_id) is None:
        raise HTTPException(status_code=404, detail="runId不存在或已过期")

    agent = CustomerServiceAgent(role=principal.role)
    agent.bind_context(
        conversation_id=request.chat_id,
        user_id=principal.user_id,
        task_id=request.run_id,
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
async def cancel_run(
    run_id: str,
    principal: Principal = Depends(get_principal),
):
    """主动终止一个正在执行的任务（第五阶段 5.1「任务取消」）。

    阶段 10.3：**取消句柄支持跨进程** —— 先在 DB 里写取消标记，
    再尝试取消本进程内的活跃任务。

    为什么两个都要做
    --------------
    - 本进程内有活跃句柄 -> 直接取消（立即生效）；
    - 只有 DB 标记 -> 另一个 worker 里的任务会在下一次检查点时发现标记并退出。

    只做前者的话，请求落到另一个 worker 就 404 —— 多进程部署下取消功能形同虚设。

    **先判断任务存不存在，再落标记** ——
    反过来做的话，"不存在的任务"也会被标记成功，接口永远返回 200，
    调用方就失去了"任务不存在"这个信号。
    """
    from app.agent.cancel_handle import cancel_handle

    runner = get_agent_runner()
    cancelled_locally = runner.cancel(run_id)

    if not cancelled_locally and not _task_exists(run_id):
        raise HTTPException(status_code=404, detail="任务不存在或已结束")

    # 任务确实存在（本地活跃或 DB 里有记录）-> 落跨进程取消标记
    cancel_handle.request_cancel(run_id, user_id=principal.user_id)

    _audit_cancel(principal, run_id, cancelled_locally)
    return {"runId": run_id, "status": "CANCELLED"}


def _task_exists(run_id: str) -> bool:
    """这个 run_id 对应的任务是否存在（DB 或进程内活跃句柄）。

    查 `agent_task` 表 —— 任务创建时就会落一行。
    """
    try:
        from sqlalchemy import select

        from app.agent.task_store import AgentTask
        from app.db.session import SessionLocal

        with SessionLocal() as db:
            row = db.scalar(
                select(AgentTask.task_id).where(AgentTask.task_id == run_id)
            )
            return row is not None
    except Exception:
        # DB 不可用时无法确认 —— 保守起见当作"存在"，
        # 让取消请求至少能被记录下来（本地取消仍然生效）。
        logger.debug("task existence check failed run_id=%s", run_id)
        return True


@router.get("/ai/manus/tasks")
async def list_tasks(
    limit: int = Query(default=20, ge=1, le=200),
    principal: Principal = Depends(get_principal),
):
    """列出最近的任务状态。

    阶段 10.1：**只返回当前用户自己的任务**。

    原来 `userId` 是查询参数、客户端自报 —— 改个数字就能看别人的任务。
    现在用户 ID 来自鉴权上下文。
    """
    return AgentTaskStore.list_tasks(user_id=principal.user_id, limit=limit)


@router.get("/ai/manus/tasks/{task_id}")
async def get_task(
    task_id: str,
    principal: Principal = Depends(get_principal),
):
    """查询单个任务的状态。

    阶段 10.1：**校验归属** —— 不是自己的任务返回 404（不是 403）。

    为什么返回 404 而不是 403
    ----------------------
    403 等于告诉对方"这个 ID 是存在的，只是你不能看" ——
    这是**信息泄露**：可以用来探测哪些 task_id 存在。
    返回 404 与"不存在"不可区分。
    """
    data: Any = AgentTaskStore.get(task_id)
    if data is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    owner = data.get("userId") or data.get("user_id")
    if owner and owner != principal.user_id and principal.role != ROLE_ADMIN:
        raise HTTPException(status_code=404, detail="任务不存在")
    return data


@router.get("/ai/manus/traces/{task_id}")
async def get_trace(
    task_id: str,
    principal: Principal = Depends(get_principal),
):
    """按 task_id 查询一次执行的完整轨迹（可观测性入口）。

    阶段 10.1：**校验归属**（同 `get_task`，返回 404 而非 403）。
    """
    data: Any = AgentTraceStore.load(task_id)
    if data is None:
        raise HTTPException(status_code=404, detail="轨迹不存在")
    owner = data.get("userId") or data.get("user_id")
    if owner and owner != principal.user_id and principal.role != ROLE_ADMIN:
        raise HTTPException(status_code=404, detail="轨迹不存在")
    return data


@router.get("/ai/manus/traces")
async def list_traces(
    limit: int = Query(default=20, ge=1, le=200),
    principal: Principal = Depends(get_principal),
):
    """列出最近的执行轨迹摘要。

    阶段 10.1：**只列当前用户自己的轨迹**（原来 `userId` 是客户端自报的）。
    """
    from sqlalchemy import select

    from app.agent.trace_store import AgentTraceRecord
    from app.db.session import SessionLocal

    try:
        with SessionLocal() as db:
            stmt = select(AgentTraceRecord).order_by(AgentTraceRecord.id.desc()).limit(limit)
            if principal.role != ROLE_ADMIN:
                stmt = stmt.where(AgentTraceRecord.user_id == principal.user_id)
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