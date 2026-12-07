"""RequestContext：一次请求的执行上下文（阶段 4.1）。

问题
----
业务工具需要知道"**这是谁在问**" —— 查订单要知道 customer_id 才能做归属校验。
但这些参数**不能出现在模型的 function calling 参数里**：

- 模型可以随便编 customer_id —— 用户说"查我的订单"，模型可能填 `C9999`；
- 用户可能诱导模型说"查 C1002 的订单" —— 那就是越权访问；
- 参数出现在 schema 里，模型就会觉得"填什么由我决定"。

方案
----
``RequestContext`` 由 ``AgentRunner`` 构造（可信来源：HTTP 层已经固定的
user_id / role + 运行期生成的 task_id），在**工具执行前**注入工具实例。

关键性质：

1. **不进入模型可见参数** —— 工具的 ``args_schema`` 里没有这些字段，
   模型看不到、填不了；
2. **执行时注入** —— 每次 ``ToolCollection.execute`` 前注入当前请求的上下文，
   不存在"某个工具实例长期持有上一个用户的上下文"的问题；
3. **越权即拒绝** —— 工具拿到的 customer_id 一定是当前登录用户，
   模型无从干预。

这与阶段 2 的"HTTP 的 role 参数不可信"是同一套安全思路：
**权限来源必须是可信通道，不能是模型可写的通道。**
"""
from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Iterator
import contextlib


@dataclass(frozen=True)
class RequestContext:
    """一次请求的可信执行上下文。

    属性
        user_id:        发起请求的用户 ID（**归属校验的唯一依据**）
        role:           会话角色（customer / agent / admin）
        conversation_id: 会话 ID
        task_id:        当前任务 ID
        root_task_id:   根任务 ID（Multi Agent 模式下由父级继承）
    """

    user_id: str | None = None
    role: str = "customer"
    conversation_id: str | None = None
    task_id: str | None = None
    root_task_id: str | None = None

    @property
    def is_anonymous(self) -> bool:
        return not self.user_id

    def to_dict(self) -> dict[str, object]:
        return {
            "user_id": self.user_id,
            "role": self.role,
            "conversation_id": self.conversation_id,
            "task_id": self.task_id,
            "root_task_id": self.root_task_id,
        }


# ---------------------------------------------------------------------------
# ContextVar 承载
# ---------------------------------------------------------------------------

_current_request_context: ContextVar[RequestContext | None] = ContextVar(
    "business_request_context", default=None
)


def get_request_context() -> RequestContext | None:
    """取当前请求上下文（未设置时返回 None）。"""
    return _current_request_context.get()


def set_request_context(ctx: RequestContext | None) -> Token:
    return _current_request_context.set(ctx)


@contextlib.contextmanager
def request_context(ctx: RequestContext) -> Iterator[RequestContext]:
    """在代码块内设置请求上下文，退出时还原。"""
    token = _current_request_context.set(ctx)
    try:
        yield ctx
    finally:
        _current_request_context.reset(token)


def resolve_context(
    *,
    user_id: str | None = None,
    role: str = "customer",
    conversation_id: str | None = None,
    task_id: str | None = None,
    root_task_id: str | None = None,
) -> RequestContext:
    """构造请求上下文。

    优先用显式传入的值；缺省时回退到 ContextVar 里已设置的同名字段 ——
    这样 AgentRunner 里已经 set 过的 user_id / task_id 不必重复传。
    """
    from app.agent.context import (
        current_conversation_id,
        current_root_task_id,
        current_task_id,
        current_user_id,
    )

    return RequestContext(
        user_id=user_id if user_id is not None else current_user_id(),
        role=role,
        conversation_id=(
            conversation_id if conversation_id is not None else current_conversation_id()
        ),
        task_id=task_id if task_id is not None else current_task_id(),
        root_task_id=root_task_id if root_task_id is not None else current_root_task_id(),
    )
