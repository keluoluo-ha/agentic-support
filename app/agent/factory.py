"""AgentFactory：按配置装配 Agent（阶段 3.1）。

背景
----
改造前 `CustomerServiceAgent.__init__` 里**硬编码**了工具集、提示词、Skill 系统：

    def __init__(self, role=..., enable_skills=True, skill_llm=None):
        tools = ToolCollection(DateTimeTool(), WebSearchTool(), ..., role=role)
        super().__init__(tools)
        self.system_prompt = SYSTEM_PROMPT
        ...
        self.attach_skills(selector, SkillLoader(registry))

问题：

- **换一套工具组合就得改这个类** —— 阶段 5 要加业务 Agent（CRM / 订单履约），
  它们的工具集完全不同，硬编码在这里就得分叉；
- **提示词和 Skill 系统绑死** —— 想换个提示词、关掉 Skill，只能改构造参数，
  没有统一的"配置"概念；
- **不好测** —— 无法用一份配置描述"这个 Agent 应该长什么样"。

方案
----
``AgentFactory`` 把"Agent 的组成"抽成**配置**：

    AgentConfig
      ├─ role            角色（决定工具可见性）
      ├─ tool_names      启用哪些工具
      ├─ prompt_ids      用哪几条提示词
      ├─ skill_root      Skill 根目录（None = 不接 Skill）
      └─ limits          执行上限

工厂按配置装配 Agent。配置可以从代码写死，也可以从 YAML/环境变量来 ——
阶段 3 先支持代码写死，阶段 6 的 Supervisor 会用它按需造子 Agent。

**关键约束**：`CustomerServiceAgent` 的**默认行为完全不变** ——
现有调用方（`CustomerServiceAgent(role=...)`）仍然拿到原来那套工具和提示词。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Callable

from app.agent.harness import HarnessLimits
from app.agent.customer_service_agent import CustomerServiceAgent
from app.prompts_registry import (
    PROMPT_NEXT_STEP,
    PROMPT_REREADING,
    PROMPT_SYSTEM,
    get_prompt_registry,
)

logger = logging.getLogger(__name__)

# 阶段 4：业务查询工具（只读；归属校验在 Port 层做）
BUSINESS_TOOL_NAMES: tuple[str, ...] = (
    "customer_get_profile",
    "customer_get_membership",
    "customer_list_service_history",
    "product_search",
    "product_get_detail",
    "product_get_price_stock",
    "product_compare",
    "order_get",
    "order_list_recent",
    "order_get_status",
    "logistics_track",
    "logistics_list_exceptions",
)

# 默认启用的工具
# 阶段 4 起包含业务查询工具 —— 验收要求"Single Agent 能回答订单、库存、
# 会员等级类问题"，这些能力必须默认可用。
DEFAULT_TOOL_NAMES: tuple[str, ...] = (
    "get_current_datetime",
    "web_search",
    "knowledge_base",
    "ask_human",
    "terminate",
    "file_operation",
    "pdf_generate",
    "resource_download",
    "web_scraping",
) + BUSINESS_TOOL_NAMES

# 工具名 -> 工厂（延迟导入，避免循环依赖）
TOOL_FACTORIES: dict[str, str] = {
    "get_current_datetime": "app.tools.DateTimeTool:DateTimeTool",
    "web_search": "app.tools.WebSearchTool:WebSearchTool",
    "knowledge_base": "app.tools.RAGSearchTool:RAGSearchTool",
    "ask_human": "app.tools.AskHumanTool:AskHumanTool",
    "terminate": "app.tools.TerminateTool:TerminateTool",
    "file_operation": "app.tools.FileOperationTool:FileOperationTool",
    "pdf_generate": "app.tools.PDFGenerationTool:PDFGenerationTool",
    "resource_download": "app.tools.ResourceDownloadTool:ResourceDownloadTool",
    "web_scraping": "app.tools.WebScrapingTool:WebScrapingTool",
    # 阶段 4：业务工具
    "customer_get_profile": "app.tools.CustomerTools:CustomerGetProfileTool",
    "customer_get_membership": "app.tools.CustomerTools:CustomerGetMembershipTool",
    "customer_list_service_history": "app.tools.CustomerTools:CustomerListServiceHistoryTool",
    "product_search": "app.tools.ProductTools:ProductSearchTool",
    "product_get_detail": "app.tools.ProductTools:ProductGetDetailTool",
    "product_get_price_stock": "app.tools.ProductTools:ProductGetPriceStockTool",
    # 阶段 8：商品对比
    "product_compare": "app.tools.ProductTools:ProductCompareTool",
    "order_get": "app.tools.OrderTools:OrderGetTool",
    "order_list_recent": "app.tools.OrderTools:OrderListRecentTool",
    "order_get_status": "app.tools.OrderTools:OrderGetStatusTool",
    "logistics_track": "app.tools.LogisticsTools:LogisticsTrackTool",
    "logistics_list_exceptions": "app.tools.LogisticsTools:LogisticsListExceptionsTool",
    # 阶段 7：写操作工具（需要用户确认）
    "order_cancel": "app.tools.WriteOperationTools:OrderCancelTool",
    "order_request_refund": "app.tools.WriteOperationTools:OrderRequestRefundTool",
    "order_change_address": "app.tools.WriteOperationTools:OrderChangeAddressTool",
    "customer_update_contact": "app.tools.WriteOperationTools:CustomerUpdateContactTool",
}


@dataclass
class AgentConfig:
    """一个 Agent 的装配配置。"""

    # 会话角色（决定工具可见性）
    role: str = "customer"
    # 启用哪些工具（按名字；不在表里的会被忽略并记 warning）
    tool_names: tuple[str, ...] = DEFAULT_TOOL_NAMES
    # 用哪几条提示词
    system_prompt_id: str = PROMPT_SYSTEM
    next_step_prompt_id: str = PROMPT_NEXT_STEP
    rereading_prompt_id: str = PROMPT_REREADING
    # Skill 根目录（None = 不接 Skill 系统）
    skill_root: str | None = "customer_service"
    # 默认 Skill 名
    default_skill: str | None = None
    # 是否允许 Skill 选择走 LLM 通道
    use_skill_llm: bool = True
    # 执行上限
    limits: HarnessLimits | None = None
    # 额外上下文（传给 Agent）
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "tool_names": list(self.tool_names),
            "system_prompt_id": self.system_prompt_id,
            "next_step_prompt_id": self.next_step_prompt_id,
            "rereading_prompt_id": self.rereading_prompt_id,
            "skill_root": self.skill_root,
            "default_skill": self.default_skill,
            "use_skill_llm": self.use_skill_llm,
            "limits": self.limits.to_dict() if self.limits else None,
        }


def _instantiate(dotted: str):
    """按 ``模块:类名`` 实例化一个工具。"""
    module_name, _, class_name = dotted.partition(":")
    module = __import__(module_name, fromlist=[class_name])
    return getattr(module, class_name)()


def build_tools(config: AgentConfig) -> list[Any]:
    """按配置构造工具实例列表。"""
    tools: list[Any] = []
    for name in config.tool_names:
        dotted = TOOL_FACTORIES.get(name)
        if dotted is None:
            logger.warning("unknown tool in config, skipped: %s", name)
            continue
        try:
            tools.append(_instantiate(dotted))
        except Exception:
            logger.exception("build tool failed tool=%s", name)
    return tools


class AgentFactory:
    """按配置装配 Agent。"""

    def __init__(self, config: AgentConfig | None = None) -> None:
        self.config = config or AgentConfig()
        self._prompt_registry = get_prompt_registry()

    # -- 提示词 -------------------------------------------------------------
    def _prompt(self, prompt_id: str) -> str:
        content = self._prompt_registry.content(prompt_id)
        if content:
            return content
        logger.warning("prompt not found, using empty text prompt_id=%s", prompt_id)
        return ""

    def prompt_hashes(self) -> dict[str, str]:
        """本次装配用到的提示词哈希（记入 Trace）。"""
        cfg = self.config
        result: dict[str, str] = {}
        for prompt_id in (
            cfg.system_prompt_id,
            cfg.next_step_prompt_id,
            cfg.rereading_prompt_id,
        ):
            prompt = self._prompt_registry.get(prompt_id)
            if prompt is not None:
                result[prompt_id] = prompt.prompt_hash
        return result

    # -- 装配 ---------------------------------------------------------------
    def create(self, **overrides: Any) -> CustomerServiceAgent:
        """按配置创建一个 Agent。

        ``overrides`` 可覆盖配置项（阶段 6 的 Supervisor 用它快速派生变体）。
        """
        cfg = self.config
        if overrides:
            from dataclasses import replace

            cfg = replace(cfg, **overrides)

        tools = build_tools(cfg)

        from app.tools.tool_collection import ToolCollection

        collection = ToolCollection(*tools, role=cfg.role)

        agent = CustomerServiceAgent.__new__(CustomerServiceAgent)
        # 绕过 CustomerServiceAgent.__init__ 的硬编码装配 —— 这正是本模块存在的意义
        from app.agent.toolcall_agent import ToolCallAgent

        ToolCallAgent.__init__(agent, collection)

        agent.system_prompt = self._prompt(cfg.system_prompt_id)
        agent.next_prompt = self._prompt(cfg.next_step_prompt_id)
        agent.rereading_prompt = self._prompt(cfg.rereading_prompt_id)

        self._attach_skills(agent, cfg)

        return agent

    @staticmethod
    def _attach_skills(agent, cfg: AgentConfig) -> None:
        """按配置接入 Skill 系统（cfg.skill_root 为 None 则不接）。"""
        if not cfg.skill_root:
            return
        try:
            from app.skills.loader import SkillLoader
            from app.skills.registry import SkillRegistry
            from app.skills.selector import SkillSelector

            root = _resolve_skill_root(cfg.skill_root)
            registry = SkillRegistry(roots=[root]).scan()
            selector = SkillSelector(
                registry,
                default_skill=cfg.default_skill,
                llm=None,
                owner=agent,
                use_llm=cfg.use_skill_llm,
            )
            agent.attach_skills(selector, SkillLoader(registry))
        except Exception:
            logger.exception("attach skills failed root=%s", cfg.skill_root)


def _resolve_skill_root(name: str):
    """把 Skill 根目录名解析成实际路径。

    ``customer_service`` -> ``app/skills/customer_service/``
    其它名字按绝对/相对路径处理。
    """
    from pathlib import Path

    from app.skills.registry import default_skills_root

    base = default_skills_root()
    candidate = base / name
    if candidate.exists():
        return candidate
    return Path(name)


# 全局默认工厂
_factory: AgentFactory | None = None


def get_agent_factory() -> AgentFactory:
    """获取全局默认 AgentFactory。"""
    global _factory
    if _factory is None:
        _factory = AgentFactory()
    return _factory
