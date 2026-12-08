"""执行上下文（ContextVar）：贯穿 task_id / user_id / root_task_id。

阶段 2 新增。

背景
----
此前 Agent、工具、持久化层要拿到 task_id / user_id，只能靠**层层手工传参**：

    controller -> agent.bind_context(...) -> agent.execution.task_id
                                              -> trace.task_id

一旦调用链变深（比如阶段 5 的 `AgentAsTool` 调子 Agent、子 Agent 调工具），
每一层都要记得传，漏一处就出现"工具拿不到 user_id → 审计记录缺字段"这类问题。

用 ContextVar 之后：

    AgentRunner 设置一次 -> 整条调用链自动可见 -> 子 Agent 自动继承

ContextVar 的两个关键性质正好匹配需求：

1. **隐式传递** —— 不改函数签名，深层调用随时可读；
2. **异步隔离** —— 每个 asyncio Task 各自一份副本，互不污染
   （普通全局变量做不到这一点，多请求并发时会串号）。

层级关系
--------
``root_task_id`` 是"根任务"，``task_id`` 是"当前任务"：

- Single Agent 模式：两者相同；
- Multi Agent 模式（阶段 5）：Supervisor 的 task_id == root_task_id，
  子 Agent 的 task_id 不同于 root_task_id，但 root_task_id 继承自父级。

这样按根任务聚合轨迹时，跨多层的调用仍能串起来。
"""
from __future__ import annotations

import contextlib
import uuid
from contextvars import ContextVar, Token
from typing import Any, Callable, Iterator

# ---------------------------------------------------------------------------
# ContextVar 定义
# ---------------------------------------------------------------------------
# 默认值 None —— 表示"未设置"，而不是某个假的空串，
# 这样"没设置"和"设置为空串"能区分开。

_current_task_id: ContextVar[str | None] = ContextVar("agent_task_id", default=None)
_current_user_id: ContextVar[str | None] = ContextVar("agent_user_id", default=None)
_current_conversation_id: ContextVar[str | None] = ContextVar(
    "agent_conversation_id", default=None
)
_current_root_task_id: ContextVar[str | None] = ContextVar("agent_root_task_id", default=None)
_current_agent_name: ContextVar[str | None] = ContextVar("agent_name", default=None)

# --- 阶段 7：事件通道 -------------------------------------------------------
# 工具（比如需要确认的写操作）需要把事件抛给上层（最终变成 SSE）。
# 工具拿不到 runner 的引用，但能通过 ContextVar 拿到一个回调。
#
# 为什么用 ContextVar 而不是参数传递：写操作工具是**通用工具**，
# 不该为了传一个回调而改所有调用方的签名。
_current_event_emitter: ContextVar[Callable[[str, dict[str, Any]], None] | None] = (
    ContextVar("agent_event_emitter", default=None)
)


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------
def current_task_id() -> str | None:
    """当前执行的任务 ID。"""
    return _current_task_id.get()


def current_user_id() -> str | None:
    """当前执行的用户 ID。"""
    return _current_user_id.get()


def current_conversation_id() -> str | None:
    """当前执行的会话 ID。"""
    return _current_conversation_id.get()


def current_root_task_id() -> str | None:
    """根任务 ID（跨子 Agent 聚合用）。"""
    return _current_root_task_id.get()


def current_agent_name() -> str | None:
    """当前 Agent 名称。"""
    return _current_agent_name.get()


# ---------------------------------------------------------------------------
# 事件通道（阶段 7）
# ---------------------------------------------------------------------------


def set_event_emitter(
    emitter: Callable[[str, dict[str, Any]], None] | None,
) -> Token:
    """设置事件回调（工具用它把事件抛给上层）。"""
    return _current_event_emitter.set(emitter)


def emit_context_event(event_type: str, payload: dict[str, Any]) -> bool:
    """抛一个上下文事件。

    返回是否成功抛出。没有设置回调时返回 False ——
    调用方不该因此失败（事件是辅助信息，不是主链路）。
    """
    emitter = _current_event_emitter.get()
    if emitter is None:
        return False
    try:
        emitter(event_type, payload)
        return True
    except Exception:
        import logging

        logging.getLogger(__name__).exception(
            "emit context event failed type=%s", event_type
        )
        return False


@contextlib.contextmanager
def event_emitter(
    emitter: Callable[[str, dict[str, Any]], None] | None,
) -> Iterator[None]:
    """在代码块内设置事件回调，退出时还原。"""
    token = _current_event_emitter.set(emitter)
    try:
        yield
    finally:
        _current_event_emitter.reset(token)


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------
def set_task_id(value: str | None) -> Token:
    return _current_task_id.set(value)


def set_user_id(value: str | None) -> Token:
    return _current_user_id.set(value)


def set_conversation_id(value: str | None) -> Token:
    return _current_conversation_id.set(value)


def set_root_task_id(value: str | None) -> Token:
    return _current_root_task_id.set(value)


def set_agent_name(value: str | None) -> Token:
    return _current_agent_name.set(value)


@contextlib.contextmanager
def execution_context(
    *,
    task_id: str | None = None,
    user_id: str | None = None,
    conversation_id: str | None = None,
    root_task_id: str | None = None,
    agent_name: str | None = None,
) -> Iterator[dict[str, str | None]]:
    """在代码块内设置执行上下文，退出时自动还原。

    用法::

        with execution_context(task_id=run_id, user_id=uid) as ctx:
            ...  # 整段调用链里的任何位置都能 current_task_id()

    参数留空表示"沿用外层的值"；显式传 None 表示"清空"。

    异常安全：``finally`` 里 reset，即使块内抛异常也能还原，
    不会把脏上下文泄漏给后续请求。
    """
    tokens = []
    # 逐个设置并记录 token（用于 finally 精确还原）
    if task_id is not None:
        tokens.append((_current_task_id, _current_task_id.set(task_id)))
    if user_id is not None:
        tokens.append((_current_user_id, _current_user_id.set(user_id)))
    if conversation_id is not None:
        tokens.append((_current_conversation_id, _current_conversation_id.set(conversation_id)))
    if root_task_id is not None:
        tokens.append((_current_root_task_id, _current_root_task_id.set(root_task_id)))
    if agent_name is not None:
        tokens.append((_current_agent_name, _current_agent_name.set(agent_name)))

    try:
        yield {
            "task_id": current_task_id(),
            "user_id": current_user_id(),
            "conversation_id": current_conversation_id(),
            "root_task_id": current_root_task_id(),
            "agent_name": current_agent_name(),
        }
    finally:
        # 逆序还原，保持与设置顺序一致的嵌套语义
        for var, token in reversed(tokens):
            var.reset(token)


def new_task_id() -> str:
    """生成一个新的任务 ID（与 controller 里原有的 uuid4 格式一致）。"""
    return str(uuid.uuid4())
