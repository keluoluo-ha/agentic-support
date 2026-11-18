# app/llm.py
"""LLM 调用层（复用 OpenAI 兼容 SDK，直连 DashScope）。

第二阶段改造点：
- 记录 Token 用量（原实现完全没有，导致评测无法统计成本）；
- 支持请求超时；
- 仅对网络抖动 / 临时服务不可做有限次数重试（不盲目重试所有异常）；
- 保持原有 ask_tool / ask_tool_stream 签名与返回结构不变，避免破坏调用方。
"""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Iterator

from openai import OpenAI

from app.advisor.logger_advisor import LoggerAdvisor
from app.schema import Message

logger = logging.getLogger(__name__)

# 默认请求超时（秒）。不设的话，某些网络异常会挂很久，拖垮 SSE 链路。
DEFAULT_TIMEOUT = 60.0
# 可恢复错误的有限重试次数
DEFAULT_MAX_RETRIES = 2
RETRY_BASE_DELAY = 0.8


@dataclass
class LLMUsage:
    """单次模型调用的 Token 用量。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "elapsed_ms": self.elapsed_ms,
        }


class LLM:
    def __init__(
        self,
        model: str = "qwen-plus",
        *,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ):
        self.client = OpenAI(
            api_key=os.getenv("DASHSCOPE_API_KEY"),
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            timeout=timeout,
            max_retries=0,  # 重试由本层控制，语义更明确（只重试可恢复错误）
        )
        self.model = model
        self.timeout = timeout
        self.max_retries = max_retries
        self.logger_advisor = LoggerAdvisor()
        # 累计用量，便于一次任务结束后统计
        self.total_usage = LLMUsage()

    # -- 内部 ---------------------------------------------------------------
    def _build_payload(
        self, messages, system_msgs=None, tools=None, stream: bool = False
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if system_msgs is not None:
            # 利用之前重载的 + 运算符：系统消息在前，历史消息在后
            full_messages = system_msgs + messages
        else:
            full_messages = messages
        payload_messages = [msg.to_dict() for msg in full_messages]
        kwargs: dict[str, Any] = {"model": self.model, "messages": payload_messages}
        if stream:
            kwargs["stream"] = True
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        return full_messages, kwargs

    @staticmethod
    def _extract_usage(response: Any) -> LLMUsage:
        """从 OpenAI 兼容响应里提取 token 用量；缺失时返回 0。"""
        usage = getattr(response, "usage", None)
        if usage is None:
            return LLMUsage()
        return LLMUsage(
            prompt_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
            completion_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
            total_tokens=int(getattr(usage, "total_tokens", 0) or 0),
        )

    @staticmethod
    def _is_retryable(exc: BaseException) -> bool:
        """只对网络抖动 / 临时服务不可用重试。

        参数错误(400)、鉴权错误(401/403)不重试 —— 重试也不会变好，只会烧钱。
        """
        import httpx

        if isinstance(exc, (TimeoutError, ConnectionError)):
            return True
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            return status in (408, 429, 500, 502, 503, 504)
        if isinstance(exc, httpx.TransportError):
            return True
        if isinstance(exc, OSError):
            return True
        return False

    def _call_with_retry(self, operation: str, full_messages, tools, call) -> tuple[Any, LLMUsage]:
        started = time.perf_counter()
        last_exc: BaseException | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = call()
                usage = self._extract_usage(response)
                usage.elapsed_ms = round((time.perf_counter() - started) * 1000, 2)
                self.total_usage.prompt_tokens += usage.prompt_tokens
                self.total_usage.completion_tokens += usage.completion_tokens
                self.total_usage.total_tokens += usage.total_tokens
                return response, usage
            except Exception as exc:
                last_exc = exc
                if attempt >= self.max_retries or not self._is_retryable(exc):
                    raise
                delay = RETRY_BASE_DELAY * (2**attempt)
                logger.warning(
                    "llm_call_retry operation=%s attempt=%s/%s delay=%.1fs error=%s",
                    operation, attempt + 1, self.max_retries + 1, delay, type(exc).__name__,
                )
                time.sleep(delay)
        raise last_exc  # pragma: no cover - 循环内必定 return 或 raise

    # -- 对外 ---------------------------------------------------------------
    def ask_tool(self, messages, system_msgs=None, tools=None) -> Any:
        """非流式调用，返回 response.choices[0].message（含 content + tool_calls）。"""
        full_messages, kwargs = self._build_payload(messages, system_msgs, tools)
        response, _usage = self._call_with_retry(
            "ask_tool",
            full_messages,
            tools,
            lambda: self.logger_advisor.around(
                "ask_tool",
                self.model,
                full_messages,
                tools,
                lambda: self.client.chat.completions.create(**kwargs),
            ),
        )
        return response.choices[0].message

    def ask_tool_with_usage(self, messages, system_msgs=None, tools=None) -> tuple[Any, LLMUsage]:
        """同 ask_tool，但额外返回 Token 用量（Agent 需要写 Trace / 统计成本）。"""
        full_messages, kwargs = self._build_payload(messages, system_msgs, tools)
        response, usage = self._call_with_retry(
            "ask_tool",
            full_messages,
            tools,
            lambda: self.logger_advisor.around(
                "ask_tool",
                self.model,
                full_messages,
                tools,
                lambda: self.client.chat.completions.create(**kwargs),
            ),
        )
        return response.choices[0].message, usage

    def ask_tool_stream(self, messages, system_msgs=None, tools=None) -> Iterator[tuple[str, Any]]:
        """流式版：stream=True 时 LLM 逐 chunk 吐 token，这里边收边 yield。

        产出 ("text", str) 与 ("tool_calls", list[dict]) 两种事件，签名与原实现一致。
        """
        full_messages, kwargs = self._build_payload(messages, system_msgs, tools, stream=True)
        started_at = self.logger_advisor.before("ask_tool_stream", self.model, full_messages, tools)
        try:
            stream = self.client.chat.completions.create(**kwargs)
            tool_calls_acc: dict[int, dict[str, Any]] = {}
            usage_acc = LLMUsage()
            for chunk in stream:
                if getattr(chunk, "usage", None):
                    chunk_usage = self._extract_usage(chunk)
                    usage_acc.prompt_tokens = chunk_usage.prompt_tokens
                    usage_acc.completion_tokens = chunk_usage.completion_tokens
                    usage_acc.total_tokens = chunk_usage.total_tokens
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta.content:
                    yield ("text", delta.content)
                if delta.tool_calls:
                    for tc in delta.tool_calls:
                        idx = tc.index
                        if idx not in tool_calls_acc:
                            tool_calls_acc[idx] = {"id": tc.id or f"call_{idx}", "name": "", "arguments": ""}
                        if tc.function:
                            if tc.function.name:
                                tool_calls_acc[idx]["name"] = tc.function.name
                            if tc.function.arguments:
                                tool_calls_acc[idx]["arguments"] += tc.function.arguments
            if tool_calls_acc:
                yield ("tool_calls", [tool_calls_acc[i] for i in sorted(tool_calls_acc)])
            self.total_usage.prompt_tokens += usage_acc.prompt_tokens
            self.total_usage.completion_tokens += usage_acc.completion_tokens
            self.total_usage.total_tokens += usage_acc.total_tokens
            if usage_acc.total_tokens:
                yield ("usage", usage_acc)
            self.logger_advisor.after("ask_tool_stream", started_at)
        except Exception as exc:
            self.logger_advisor.after("ask_tool_stream", started_at, error=exc)
            raise
