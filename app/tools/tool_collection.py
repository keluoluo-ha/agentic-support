"""工具集合：聚合一组 LangChain Tool，供 Agent 以 function calling 形式使用。

第五阶段改造（8.1/8.2）：
- 引入 `ToolRegistry`：工具 + 结构化元数据（分类/只读/超时/最低角色/风险）；
- 引入**角色**：`ToolCollection(role=...)` 只把该角色允许的工具暴露给模型
  —— 越权工具模型**根本看不到**，而不是"看到了但被拒绝"；
- 未知工具名抛 `ToolNotFoundError`（可恢复为 Observation），而不是裸 KeyError；
- 保留 `to_params()` / `execute()` 原有签名，兼容既有调用方。

阶段 4 改造（4.1/4.7）：
- **执行前注入 `RequestContext`** —— 业务工具由此拿到可信的 user_id
  做归属校验，customer_id **不进入模型可见参数**；
- **执行后走输出护栏** —— 工具返回值脱敏 + 外部来源打"不可信资料"标记；
- 护栏拦截**不抛 500**：转成 Observation 回灌模型 + 记 Trace。
"""
from __future__ import annotations

import logging
from typing import Any, Iterable

from app.agent.exceptions import ToolNotFoundError, ToolPermissionError
from app.guardrails import guard_output
from app.ports.request_context import RequestContext, request_context
from app.tools.registry import (
    DEFAULT_METADATA,
    DEFAULT_ROLE,
    ROLE_TOOLS,
    ToolMetadata,
    ToolRegistry,
    role_at_least,
)
from langchain_core.tools import BaseTool

logger = logging.getLogger(__name__)


class ToolCollection:
    """聚合一组 LangChain Tool，供 Agent 以 function calling 形式使用。

    参数
        tools: 工具实例列表
        role:  当前会话角色，决定哪些工具可见（默认 member）
    """

    def __init__(
        self,
        *tools: BaseTool,
        role: str = DEFAULT_ROLE,
        registry: ToolRegistry | None = None,
        request_context: RequestContext | None = None,
    ) -> None:
        self.tools = list(tools)
        self.tool_map = {t.name: t for t in self.tools}
        self.role = role
        self.registry = registry or ToolRegistry(self.tools)
        # 阶段 4：本次执行的可信上下文（user_id 等）。AgentRunner 会在每次执行前更新。
        self._request_context = request_context
        # 阶段 4.7：护栏是否已拦截本次输入。拦截后禁止执行业务工具 ——
        # 模型可能不理会系统消息里的说明仍去调工具，执行侧必须再拦一道。
        self.guard_blocked = False
        # 未显式传入的工具有默认元数据
        for name in self.tool_map:
            if self.registry.metadata(name) is None:
                self.registry.register_metadata(DEFAULT_METADATA.get(name) or ToolMetadata(name=name))

    # -- 请求上下文（阶段 4.1） ---------------------------------------------
    @property
    def request_context(self) -> RequestContext | None:
        """当前的可信执行上下文。"""
        return self._request_context

    def set_request_context(self, ctx: RequestContext | None) -> None:
        """更新执行上下文（AgentRunner 在每次执行前调用）。"""
        self._request_context = ctx

    def _resolve_context(self) -> RequestContext | None:
        """取执行上下文。

        优先用本集合上显式设置的（AgentRunner 注入），
        否则退回 ContextVar 里的（``request_context`` 上下文管理器）。
        """
        if self._request_context is not None:
            return self._request_context
        from app.ports.request_context import get_request_context

        return get_request_context()

    # -- 角色过滤 -----------------------------------------------------------
    @property
    def visible_tools(self) -> list[BaseTool]:
        """当前角色可见的工具。"""
        return self.registry.allowed_for_role(self.role)

    @property
    def visible_tool_map(self) -> dict[str, BaseTool]:
        return {t.name: t for t in self.visible_tools}

    @property
    def denied_tools(self) -> list[str]:
        """当前角色不可见的工具名（审计用）。"""
        return self.registry.denied_for_role(self.role)

    def set_role(self, role: str) -> None:
        """切换角色（会话维度）。"""
        self.role = role

    # -- 对外接口 -----------------------------------------------------------
    def to_params(self) -> list[dict[str, Any]]:
        """所有【当前角色可见的】工具 -> OpenAI function calling 参数。"""
        return [t.to_param() for t in self.visible_tools]

    def to_langchain_tools(self) -> list[BaseTool]:
        """原生 LangChain 工具列表（当前角色可见的）。"""
        return list(self.visible_tools)

    def has(self, name: str) -> bool:
        return name in self.tool_map

    def names(self) -> list[str]:
        return [t.name for t in self.tools]

    def all_tools(self) -> list[BaseTool]:
        """全部工具（含当前角色不可见的）。"""
        return list(self.tools)

    def metadata(self, name: str) -> ToolMetadata | None:
        return self.registry.metadata(name)

    async def execute(self, name: str, tool_input: dict[str, Any]) -> Any:
        """通过 LangChain 的 ainvoke 执行工具（含 Pydantic 参数校验）。

        四层保护：
        1. **可见性检查** —— 越权工具（当前角色不可见）直接拒绝执行。
           模型本来看不到它，但模型可能"幻觉"出工具名或参数，
           所以执行侧也要拦一道（纵深防御）。
        2. **未知工具名** —— 抛 ToolNotFoundError（可恢复为 Observation），
           而不是裸 KeyError。
        3. **上下文注入**（阶段 4.1）—— 执行前把可信的 `RequestContext`
           注入，业务工具据此做归属校验。customer_id **不在模型参数里**。
        4. **输出护栏**（阶段 4.7）—— 执行后对返回值脱敏，
           外部来源打"不可信资料"标记。

        1/2 抛 AgentError 子类，会被 S2 的异常分类转成 Observation 回灌给模型。
        """
        tool = self.tool_map.get(name)
        if tool is None:
            raise ToolNotFoundError(
                f"工具 {name} 不存在，可用工具: {', '.join(sorted(self.visible_tool_map))}",
                tool_name=name,
            )
        if name not in self.visible_tool_map:
            raise ToolPermissionError(
                f"当前角色（{self.role}）无权使用工具 {name}",
                tool_name=name,
            )

        # 阶段 4.7：护栏已拦截本次输入 -> 禁止执行工具。
        # 模型可能不理会系统消息里的拦截说明仍去调工具，执行侧必须再拦一道。
        # 抛 ToolPermissionError（可恢复为 Observation 回灌），不 500。
        if self.guard_blocked:
            raise ToolPermissionError(
                "本次请求已被安全策略拦截，工具调用不再执行；"
                "请向用户说明你能提供的客服服务范围，不要重试。",
                tool_name=name,
            )

        ctx = self._resolve_context()
        if ctx is not None:
            with request_context(ctx):
                result = await tool.ainvoke(tool_input)
        else:
            result = await tool.ainvoke(tool_input)

        # 阶段 4.7：输出护栏（脱敏 + 不可信标记）
        metadata = self.metadata(name)
        guarded = guard_output(result, tool_name=name, metadata=metadata)
        if guarded.sanitized or guarded.marked_untrusted:
            logger.info(
                "tool output guarded tool=%s sanitized=%s untrusted=%s findings=%s",
                name, guarded.sanitized, guarded.marked_untrusted, guarded.findings,
            )
        return guarded.content
