"""Agent 执行期异常分类。

设计依据（第一阶段审查报告 H / P0-3）：
工具失败不应该直接终止整轮对话（C2），而应该被转换成一条明确的 Observation
回灌给模型，让模型自己判断是"改参数重试"还是"换方案"。

分类原则：
- RECOVERABLE：网络波动、临时服务不可用 —— 允许有限次数重试；
- ARGUMENT / PERMISSION / NOT_FOUND：参数错误、权限拦截、工具不存在 —— 立即回灌，不重试；
- TIMEOUT：单次工具超时 —— 允许重试，但由上层限制总次数；
- CANCELLED：用户主动终止 / 总超时 —— 直接终止任务。

对外统一暴露 `error_code`（稳定的字符串枚举），Trace、评测归因、Observation 都用它，
避免依赖异常类名做字符串判断。
"""
from __future__ import annotations

from enum import StrEnum
from typing import Any


class ErrorCategory(StrEnum):
    """异常大类，决定重试策略。"""

    RECOVERABLE = "RECOVERABLE"      # 可恢复：网络抖动、临时服务不可用
    ARGUMENT = "ARGUMENT"            # 参数错误：模型给的入参不合法
    PERMISSION = "PERMISSION"        # 权限 / 安全拦截
    NOT_FOUND = "NOT_FOUND"          # 工具或资源不存在
    TIMEOUT = "TIMEOUT"              # 超时
    CANCELLED = "CANCELLED"          # 被取消
    INTERNAL = "INTERNAL"            # 代码内部错误
    UNKNOWN = "UNKNOWN"


class ErrorCode(StrEnum):
    """稳定错误码：Trace / 评测归因 / Observation 统一使用。"""

    TOOL_NETWORK = "TOOL_NETWORK"
    TOOL_TIMEOUT = "TOOL_TIMEOUT"
    TOOL_ARGUMENT = "TOOL_ARGUMENT"
    TOOL_PERMISSION = "TOOL_PERMISSION"
    TOOL_NOT_FOUND = "TOOL_NOT_FOUND"
    TOOL_INTERNAL = "TOOL_INTERNAL"
    TOOL_UNKNOWN = "TOOL_UNKNOWN"
    TOOL_RESULT_INVALID = "TOOL_RESULT_INVALID"
    LLM_NETWORK = "LLM_NETWORK"
    LLM_INVALID_RESPONSE = "LLM_INVALID_RESPONSE"
    AGENT_CANCELLED = "AGENT_CANCELLED"
    AGENT_TIMEOUT = "AGENT_TIMEOUT"
    AGENT_MAX_STEPS = "AGENT_MAX_STEPS"
    AGENT_MAX_TOOL_CALLS = "AGENT_MAX_TOOL_CALLS"
    AGENT_INTERNAL = "AGENT_INTERNAL"


# 建议模型采取的行动，作为 Observation 的一部分
_HINTS: dict[ErrorCategory, str] = {    ErrorCategory.RECOVERABLE: "这是临时性错误，可修正参数后重试一次；若仍失败请改用其他方式完成目标。",
    ErrorCategory.TIMEOUT: "本次调用超时，请缩小查询范围或减少输入规模后重试。",
    ErrorCategory.ARGUMENT: "参数不合法，请根据错误说明修正参数格式后重新调用；不要重复使用同样的错误参数。",
    ErrorCategory.PERMISSION: "该操作被安全策略拒绝，请不要重试，请改用被允许的方式或向用户说明。",
    ErrorCategory.NOT_FOUND: "目标不存在，请确认名称/路径是否正确，或改用其他方式。",
    ErrorCategory.CANCELLED: "任务已被取消。",
}


class AgentError(Exception):
    """所有 Agent 执行期错误的基类。"""

    category: ErrorCategory = ErrorCategory.UNKNOWN
    code: ErrorCode = ErrorCode.AGENT_INTERNAL

    def __init__(
        self,
        message: str,
        *,
        tool_name: str | None = None,
        detail: str | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.tool_name = tool_name
        self.detail = detail
        self.hint = hint or _HINTS.get(self.category, "")

    @property
    def recoverable(self) -> bool:
        """是否允许有限次数重试。"""
        return self.category in (ErrorCategory.RECOVERABLE, ErrorCategory.TIMEOUT)

    def to_observation(self) -> str:
        """转成回灌给模型的 Observation 文本。"""
        parts = [f"错误类型: {self.code}", f"原因: {self.message}"]
        if self.tool_name:
            parts.insert(0, f"工具: {self.tool_name}")
        if self.detail:
            parts.append(f"详细信息: {self.detail}")
        if self.hint:
            parts.append(f"建议: {self.hint}")
        return "[工具调用失败] " + " | ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": str(self.code),
            "category": str(self.category),
            "message": self.message,
            "tool_name": self.tool_name,
            "detail": self.detail,
        }


class ToolNetworkError(AgentError):
    category = ErrorCategory.RECOVERABLE
    code = ErrorCode.TOOL_NETWORK


class ToolTimeoutError(AgentError):
    category = ErrorCategory.TIMEOUT
    code = ErrorCode.TOOL_TIMEOUT


class ToolArgumentError(AgentError):
    category = ErrorCategory.ARGUMENT
    code = ErrorCode.TOOL_ARGUMENT


class ToolPermissionError(AgentError):
    category = ErrorCategory.PERMISSION
    code = ErrorCode.TOOL_PERMISSION


class ToolNotFoundError(AgentError):
    category = ErrorCategory.NOT_FOUND
    code = ErrorCode.TOOL_NOT_FOUND


class ToolExecutionError(AgentError):
    category = ErrorCategory.INTERNAL
    code = ErrorCode.TOOL_INTERNAL


class LLMNetworkError(AgentError):
    category = ErrorCategory.RECOVERABLE
    code = ErrorCode.LLM_NETWORK


class LLMInvalidResponseError(AgentError):
    category = ErrorCategory.INTERNAL
    code = ErrorCode.LLM_INVALID_RESPONSE


class AgentCancelledError(AgentError):
    category = ErrorCategory.CANCELLED
    code = ErrorCode.AGENT_CANCELLED


class AgentTimeoutError(AgentError):
    category = ErrorCategory.CANCELLED
    code = ErrorCode.AGENT_TIMEOUT


class MaxStepsExceededError(AgentError):
    category = ErrorCategory.CANCELLED
    code = ErrorCode.AGENT_MAX_STEPS


class MaxToolCallsExceededError(AgentError):
    category = ErrorCategory.CANCELLED
    code = ErrorCode.AGENT_MAX_TOOL_CALLS


# 常见 Python 异常 -> AgentError 的映射。
# 注意：json.JSONDecodeError 是 ValueError 的子类，必须先于 ValueError 判断。
_ARGUMENT_EXCS = (ValueError, TypeError, KeyError, AttributeError)


def _friendly_llm_message(raw: str) -> str | None:
    """把云厂商原始报错翻译成面向用户的友好文案。

    联调发现（S10）：DashScope 欠费时 OpenAI 兼容层抛
    `Error code: 400 - {... 'Arrearage' ... overdue-payment ...}`，
    原样透传到前端 SSE 会变成天书且泄露计费细节。这里做一层翻译，
    原始细节保留在 `detail` 里供 Trace/日志排查，前端只看到友好文案。
    """
    lowered = raw.lower()
    if "arrearage" in lowered or "overdue" in lowered or "欠费" in raw:
        return "模型服务暂时不可用（账户欠费），请稍后再试或联系管理员处理"
    if "invalid api key" in lowered or "unauthorized" in lowered or "401" in lowered:
        return "模型服务鉴权失败，请联系管理员检查服务配置"
    if "quota" in lowered or "rate limit" in lowered or "429" in lowered:
        return "模型服务当前繁忙（限流），请稍后重试"
    return None


def friendly_user_message(exc: BaseException) -> str:
    """给 SSE/前端展示的用户侧文案：优先友好翻译，兜底原文（截断防刷屏）。"""
    raw = str(exc) or exc.__class__.__name__
    mapped = _friendly_llm_message(raw)
    if mapped:
        return mapped
    return raw[:300]


def classify_exception(exc: BaseException, tool_name: str | None = None) -> AgentError:
    """把任意异常归类成 AgentError。

    - TimeoutError / asyncio.TimeoutError -> 超时（可重试）
    - ConnectionError / requests 风格的网络异常 -> 可恢复网络错误
    - PermissionError -> 权限拦截
    - FileNotFoundError / LookupError -> 资源不存在
    - json.JSONDecodeError -> 参数错误（JSON 非法）
    - ValueError / TypeError / KeyError -> 参数错误
    - 其它 -> 内部错误
    """
    import asyncio
    import json as _json

    if isinstance(exc, AgentError):
        if exc.tool_name is None:
            exc.tool_name = tool_name
        return exc

    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return ToolTimeoutError(str(exc) or "操作超时", tool_name=tool_name)
    if isinstance(exc, PermissionError):
        return ToolPermissionError(str(exc) or "操作被拒绝", tool_name=tool_name)
    if isinstance(exc, FileNotFoundError):
        return ToolNotFoundError(str(exc) or "资源不存在", tool_name=tool_name)
    if isinstance(exc, LookupError):
        return ToolNotFoundError(str(exc) or "资源不存在", tool_name=tool_name)
    if isinstance(exc, _json.JSONDecodeError):
        return ToolArgumentError("工具参数不是合法 JSON", tool_name=tool_name, detail=str(exc))
    if isinstance(exc, ConnectionError):
        return ToolNetworkError(str(exc) or "网络连接失败", tool_name=tool_name)
    if isinstance(exc, OSError):
        return ToolNetworkError(str(exc) or "外部服务不可用", tool_name=tool_name)
    if isinstance(exc, _ARGUMENT_EXCS):
        return ToolArgumentError(str(exc) or "参数不合法", tool_name=tool_name)
    return ToolExecutionError(str(exc) or exc.__class__.__name__, tool_name=tool_name)
