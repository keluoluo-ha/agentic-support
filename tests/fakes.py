"""测试替身：假 LLM、假工具。

目的：所有单元测试都不产生真实付费模型调用，也不连外部服务。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Iterator

from app.schema import Function, Message, ToolCall


@dataclass
class FakeFunction:
    """模拟 OpenAI tool_call.function 结构。"""

    name: str
    arguments: str


@dataclass
class FakeToolCall:
    """模拟 OpenAI 的 tool_call 结构（与真实 SDK 一致：.id / .function.name）。"""

    id: str
    function: FakeFunction

    @property
    def name(self) -> str:
        return self.function.name


@dataclass
class FakeResponse:
    """模拟 OpenAI ChatCompletion message。"""

    content: str = ""
    tool_calls: list[FakeToolCall] = field(default_factory=list)
    usage: Any = None


class FakeUsage:
    def __init__(self, prompt_tokens: int = 10, completion_tokens: int = 5):
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.total_tokens = prompt_tokens + completion_tokens


class FakeLLM:
    """按预设脚本返回响应的假 LLM。

    `scripts` 是一个列表，每轮调用弹出一个元素：
      - str  -> 纯文本回复
      - dict -> {"content": str, "tools": [(name, args_dict), ...]}
    """

    def __init__(self, scripts: list[Any], model: str = "fake-model"):
        self.model = model
        self.scripts = list(scripts)
        self.calls: list[dict[str, Any]] = []
        self.total_usage = type("U", (), {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})()

    def _next(self) -> FakeResponse:
        if not self.scripts:
            return FakeResponse(content="（测试脚本已耗尽）")
        item = self.scripts.pop(0)
        if isinstance(item, str):
            return FakeResponse(content=item, usage=FakeUsage())
        if isinstance(item, FakeResponse):
            return item
        calls = [
            FakeToolCall(
                id=f"call_{index}",
                function=FakeFunction(name=name, arguments=json.dumps(args, ensure_ascii=False)),
            )
            for index, (name, args) in enumerate(item.get("tools", []))
        ]
        return FakeResponse(content=item.get("content", ""), tool_calls=calls, usage=FakeUsage())

    def _record(self, messages, system_msgs, tools):
        """记录本次调用。

        注意：LLM 层会把 system_msgs 与 messages 合并后发给模型，
        所以这里也按同样的顺序合并，保证测试能看到完整上下文
        （Skill 指令就是通过 system_msgs 注入的）。
        """
        full = list(system_msgs or []) + list(messages or [])
        self.calls.append({"messages": full, "system_msgs": list(system_msgs or []),
                           "user_messages": list(messages or []), "tools": tools})

    def ask_tool(self, messages, system_msgs=None, tools=None):
        self._record(messages, system_msgs, tools)
        return self._next()

    def ask_tool_with_usage(self, messages, system_msgs=None, tools=None):
        self._record(messages, system_msgs, tools)
        response = self._next()
        usage = response.usage or FakeUsage()
        self.total_usage.prompt_tokens += usage.prompt_tokens
        self.total_usage.completion_tokens += usage.completion_tokens
        self.total_usage.total_tokens += usage.total_tokens
        return response, usage

    def ask_tool_stream(self, messages, system_msgs=None, tools=None) -> Iterator[tuple[str, Any]]:
        self._record(messages, system_msgs, tools)
        response = self._next()
        if response.content:
            # 按 3 字一段切，模拟流式增量
            for index in range(0, len(response.content), 3):
                yield ("text", response.content[index:index + 3])
        if response.tool_calls:
            yield ("tool_calls", [
                {"id": c.id, "name": c.function.name, "arguments": c.function.arguments}
                for c in response.tool_calls
            ])
        usage = response.usage or FakeUsage()
        self.total_usage.prompt_tokens += usage.prompt_tokens
        self.total_usage.completion_tokens += usage.completion_tokens
        self.total_usage.total_tokens += usage.total_tokens
        yield ("usage", usage)


class RecordingTool:
    """记录调用参数的工具替身（实现 LangChain BaseTool 需要的接口）。"""

    def __init__(self, name: str, result: Any = "ok", raises: Exception | None = None,
                 description: str = "测试工具", args_schema: Any = None):
        self.name = name
        self.description = description
        self.result = result
        self.raises = raises
        self.args_schema = args_schema
        self.calls: list[dict[str, Any]] = []

    def to_param(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {"type": "object", "properties": {}},
        }

    async def ainvoke(self, tool_input: dict[str, Any]) -> Any:
        self.calls.append(tool_input)
        if self.raises is not None:
            raise self.raises
        return self.result
