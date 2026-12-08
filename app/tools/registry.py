"""统一工具注册表（第五阶段 8.1）。

原状：工具只是一串 `ToolCollection(BaseTool, ...)`，没有元数据、没有权限概念、
没有超时/只读标记。导致"哪些工具在什么场景下可用"完全靠人记。

本模块给每个工具补上结构化元数据，并引入**角色（role）** 概念：

    Role（会话角色）-> 允许使用的工具集合

权限模型（按角色/会话声明）：
- `customer` 客户（默认）：只能查，不能写文件，不能生成 PDF
- `agent`    客服坐席：可写工作目录文件、可生成 PDF、可下载资源
- `admin`    管理员：额外允许执行受限运维命令

> 2026-12 改造说明：
> 1. 角色由 visitor/member/developer 重命名为 customer/agent/admin，与目标架构一致；
> 2. `terminal` 工具在客服场景**彻底移除**（经用户确认），
>    工具实现文件 `app/tools/TerminalOperationTool.py` 一并删除。

选择器只把**当前角色允许的工具**暴露给模型（`to_params`），
所以越权工具模型根本看不到，而不是"看到了但被拒绝"。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Iterable

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 角色
# ---------------------------------------------------------------------------

ROLE_CUSTOMER = "customer"
ROLE_AGENT = "agent"
ROLE_ADMIN = "admin"

# 旧角色常量名的过渡别名（业务代码请使用上面的新名）
ROLE_VISITOR = ROLE_CUSTOMER
ROLE_MEMBER = ROLE_AGENT
ROLE_DEVELOPER = ROLE_ADMIN

# 角色 -> 允许的工具名
ROLE_TOOLS: dict[str, tuple[str, ...]] = {
    ROLE_CUSTOMER: (
        "get_current_datetime",
        "web_search",
        "knowledge_base",
        "web_scraping",
        "ask_human",
        "terminate",
        # 阶段 4：业务查询工具（只读；归属校验在 Port 层）
        "customer_get_profile",
        "customer_get_membership",
        "customer_list_service_history",
        "product_search",
        "product_get_detail",
        "product_get_price_stock",
        # 阶段 8：商品对比
        "product_compare",
        "order_get",
        "order_list_recent",
        "order_get_status",
        "logistics_track",
        "logistics_list_exceptions",
        # 阶段 7：写操作工具（需用户确认）
        "order_cancel",
        "order_request_refund",
        "order_change_address",
        "customer_update_contact",
    ),
    ROLE_AGENT: (
        "get_current_datetime",
        "web_search",
        "knowledge_base",
        "web_scraping",
        "ask_human",
        "terminate",
        "file_operation",
        "pdf_generate",
        "resource_download",
        # 阶段 4：坐席同样能查业务数据
        "customer_get_profile",
        "customer_get_membership",
        "customer_list_service_history",
        "product_search",
        "product_get_detail",
        "product_get_price_stock",
        # 阶段 8：商品对比
        "product_compare",
        "order_get",
        "order_list_recent",
        "order_get_status",
        "logistics_track",
        "logistics_list_exceptions",
        # 阶段 7：写操作工具（需用户确认）
        "order_cancel",
        "order_request_refund",
        "order_change_address",
        "customer_update_contact",
    ),
    ROLE_ADMIN: (
        "get_current_datetime",
        "web_search",
        "knowledge_base",
        "web_scraping",
        "ask_human",
        "terminate",
        "file_operation",
        "pdf_generate",
        "resource_download",
        "customer_get_profile",
        "customer_get_membership",
        "customer_list_service_history",
        "product_search",
        "product_get_detail",
        "product_get_price_stock",
        # 阶段 8：商品对比
        "product_compare",
        "order_get",
        "order_list_recent",
        "order_get_status",
        "logistics_track",
        "logistics_list_exceptions",
        # 阶段 7：写操作工具（需用户确认）
        "order_cancel",
        "order_request_refund",
        "order_change_address",
        "customer_update_contact",
    ),
}

DEFAULT_ROLE = ROLE_CUSTOMER


# ---------------------------------------------------------------------------
# 工具元数据
# ---------------------------------------------------------------------------

# 工具分类
CATEGORY_TIME = "time"
CATEGORY_SEARCH = "search"
CATEGORY_KNOWLEDGE = "knowledge"
CATEGORY_INTERACTION = "interaction"
CATEGORY_FILE = "file"
CATEGORY_EXECUTION = "execution"
# 阶段 4：业务数据类工具
CATEGORY_BUSINESS = "business"

# ---------------------------------------------------------------------------
# 数据域（data_scope）
# ---------------------------------------------------------------------------
# 工具能碰到的数据域。归属校验的基础 —— `own` 表示"只能访问自己的数据"。

DATA_SCOPE_NONE = "none"            # 不接触业务数据
DATA_SCOPE_PUBLIC = "public"        # 公开数据（商品目录等，任何人可查）
DATA_SCOPE_OWN = "own"              # 只能访问自己的数据（订单、物流、工单）
DATA_SCOPE_INTERNAL = "internal"    # 内部数据（需更高权限）


@dataclass
class ToolMetadata:
    """一个工具的治理元数据。"""

    name: str
    description: str = ""
    category: str = CATEGORY_INTERACTION
    # 是否只读（只读工具风险低，可放心开放给 visitor）
    read_only: bool = True
    # 默认超时（秒）
    timeout: float = 30.0
    # 该工具需要的最低角色
    min_role: str = ROLE_CUSTOMER
    # 风险等级：low / medium / high
    risk: str = "low"
    # 额外标签
    tags: list[str] = field(default_factory=list)

    # --- 阶段 4 新增字段 ---------------------------------------------
    # 数据域：这个工具能碰到哪一类数据。
    # `own` 的工具必须做归属校验（OrderPort / LogisticsPort 在 Port 层做）。
    data_scope: str = DATA_SCOPE_NONE
    # 是否需要用户确认才能执行（写操作为 True）。
    # 阶段 4 只做标记；阶段 7 实现确认流程（ConfirmationService）。
    requires_confirmation: bool = False
    # 是否为外部系统工具（未来的 MCP 工具走这里接入）。
    # 外部工具的返回值一律视为"不可信资料"。
    external: bool = False
    # 副作用声明：写入外部系统 / 修改本地状态 / 发送通知 等。
    # 空列表表示纯读。
    side_effects: list[str] = field(default_factory=list)
    # 需要的权限点（比 min_role 更细粒度）。
    # 例：["order.read", "logistics.read"]
    required_permissions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "category": self.category,
            "read_only": self.read_only,
            "timeout": self.timeout,
            "min_role": self.min_role,
            "risk": self.risk,
            "tags": list(self.tags),
            # 阶段 4
            "data_scope": self.data_scope,
            "requires_confirmation": self.requires_confirmation,
            "external": self.external,
            "side_effects": list(self.side_effects),
            "required_permissions": list(self.required_permissions),
        }


# 角色等级（数字越大权限越高）
ROLE_LEVEL: dict[str, int] = {
    ROLE_CUSTOMER: 0,
    ROLE_AGENT: 1,
    ROLE_ADMIN: 2,
}


def role_at_least(role: str, required: str) -> bool:
    """当前角色是否 >= 要求的最低角色。"""
    return ROLE_LEVEL.get(role, 0) >= ROLE_LEVEL.get(required, 0)


# 工具默认元数据表（未显式登记的工具走这里的兜底）
DEFAULT_METADATA: dict[str, ToolMetadata] = {
    "get_current_datetime": ToolMetadata(
        name="get_current_datetime", category=CATEGORY_TIME,
        description="获取当前日期时间", read_only=True, timeout=5.0, risk="low",
    ),
    "web_search": ToolMetadata(
        name="web_search", category=CATEGORY_SEARCH,
        description="联网搜索公开信息", read_only=True, timeout=30.0, risk="low",
    ),
    "knowledge_base": ToolMetadata(
        name="knowledge_base", category=CATEGORY_KNOWLEDGE,
        description="检索知识库（RAG）", read_only=True, timeout=30.0, risk="low",
    ),
    "web_scraping": ToolMetadata(
        name="web_scraping", category=CATEGORY_SEARCH,
        description="抓取指定网页正文", read_only=True, timeout=30.0, risk="medium",
    ),
    "ask_human": ToolMetadata(
        name="ask_human", category=CATEGORY_INTERACTION,
        description="向用户提问并等待回答", read_only=True, timeout=120.0, risk="low",
    ),
    "terminate": ToolMetadata(
        name="terminate", category=CATEGORY_INTERACTION,
        description="结束当前任务并返回最终结果", read_only=True, timeout=5.0, risk="low",
    ),
    "file_operation": ToolMetadata(
        name="file_operation", category=CATEGORY_FILE,
        description="在受限工作目录内读取、写入或列出文件",
        read_only=False, timeout=15.0, min_role=ROLE_AGENT, risk="medium",
    ),
    "pdf_generate": ToolMetadata(
        name="pdf_generate", category=CATEGORY_FILE,
        description="生成 PDF 文档", read_only=False, timeout=60.0,
        min_role=ROLE_AGENT, risk="medium",
    ),
    "resource_download": ToolMetadata(
        name="resource_download", category=CATEGORY_FILE,
        description="下载网络资源到本地工作目录", read_only=False, timeout=60.0,
        min_role=ROLE_AGENT, risk="medium",
    ),
}


# ---------------------------------------------------------------------------
# 业务工具元数据（阶段 4）
# ---------------------------------------------------------------------------
# `data_scope` 标注工具能碰到的数据域，是归属校验的依据：
# - `own` 的工具只能访问当前登录用户自己的数据；
# - `public` 的工具（商品目录）任何人可查。
#
# `required_permissions` 比 `min_role` 更细 —— 阶段 7 的写操作会用到。

BUSINESS_TOOL_METADATA: dict[str, ToolMetadata] = {
    # -- 客户 --
    "customer_get_profile": ToolMetadata(
        name="customer_get_profile", category=CATEGORY_BUSINESS,
        description="查询当前用户的客户档案", read_only=True, timeout=10.0,
        data_scope=DATA_SCOPE_OWN, required_permissions=["customer.read"],
    ),
    "customer_get_membership": ToolMetadata(
        name="customer_get_membership", category=CATEGORY_BUSINESS,
        description="查询当前用户的会员信息", read_only=True, timeout=10.0,
        data_scope=DATA_SCOPE_OWN, required_permissions=["membership.read"],
    ),
    "customer_list_service_history": ToolMetadata(
        name="customer_list_service_history", category=CATEGORY_BUSINESS,
        description="查询当前用户的历史服务记录", read_only=True, timeout=10.0,
        data_scope=DATA_SCOPE_OWN, required_permissions=["customer.read"],
    ),
    # -- 商品（公开数据） --
    "product_search": ToolMetadata(
        name="product_search", category=CATEGORY_BUSINESS,
        description="按关键词搜索商品", read_only=True, timeout=10.0,
        data_scope=DATA_SCOPE_PUBLIC, required_permissions=["product.read"],
    ),
    "product_get_detail": ToolMetadata(
        name="product_get_detail", category=CATEGORY_BUSINESS,
        description="查询商品详情", read_only=True, timeout=10.0,
        data_scope=DATA_SCOPE_PUBLIC, required_permissions=["product.read"],
    ),
    "product_get_price_stock": ToolMetadata(
        name="product_get_price_stock", category=CATEGORY_BUSINESS,
        description="查询商品价格与库存", read_only=True, timeout=10.0,
        data_scope=DATA_SCOPE_PUBLIC, required_permissions=["product.read"],
    ),
    # -- 商品对比（阶段 8.1） --
    "product_compare": ToolMetadata(
        name="product_compare", category=CATEGORY_BUSINESS,
        description="横向对比多个商品的规格、价格与库存",
        read_only=True, timeout=15.0,
        data_scope=DATA_SCOPE_PUBLIC, required_permissions=["product.read"],
    ),
    # -- 订单（归属校验） --
    "order_get": ToolMetadata(
        name="order_get", category=CATEGORY_BUSINESS,
        description="查询订单详情", read_only=True, timeout=10.0,
        data_scope=DATA_SCOPE_OWN, required_permissions=["order.read"],
    ),
    "order_list_recent": ToolMetadata(
        name="order_list_recent", category=CATEGORY_BUSINESS,
        description="查询最近订单", read_only=True, timeout=10.0,
        data_scope=DATA_SCOPE_OWN, required_permissions=["order.read"],
    ),
    "order_get_status": ToolMetadata(
        name="order_get_status", category=CATEGORY_BUSINESS,
        description="查询订单状态", read_only=True, timeout=10.0,
        data_scope=DATA_SCOPE_OWN, required_permissions=["order.read"],
    ),
    # -- 物流（归属校验） --
    "logistics_track": ToolMetadata(
        name="logistics_track", category=CATEGORY_BUSINESS,
        description="查询物流轨迹", read_only=True, timeout=10.0,
        data_scope=DATA_SCOPE_OWN, required_permissions=["logistics.read"],
    ),
    "logistics_list_exceptions": ToolMetadata(
        name="logistics_list_exceptions", category=CATEGORY_BUSINESS,
        description="查询物流异常", read_only=True, timeout=10.0,
        data_scope=DATA_SCOPE_OWN, required_permissions=["logistics.read"],
    ),
    # -- 写操作（阶段 7） ---------------------------------------------------
    # `requires_confirmation=True` —— 执行前必须拿到有效的确认凭据。
    # `read_only=False` —— 写操作，不能默认开放给所有人。
    # `risk=high` —— 会改变业务状态。
    "order_cancel": ToolMetadata(
        name="order_cancel", category=CATEGORY_BUSINESS,
        description="取消当前用户的订单（需要用户确认）",
        read_only=False, timeout=15.0, risk="high",
        data_scope=DATA_SCOPE_OWN, requires_confirmation=True,
        required_permissions=["order.write"],
        side_effects=["order.status=CANCELLED"],
    ),
    "order_request_refund": ToolMetadata(
        name="order_request_refund", category=CATEGORY_BUSINESS,
        description="为当前用户的订单申请退款（需要用户确认）",
        read_only=False, timeout=15.0, risk="high",
        data_scope=DATA_SCOPE_OWN, requires_confirmation=True,
        required_permissions=["order.write"],
        side_effects=["order.status=REFUND_PENDING"],
    ),
    "order_change_address": ToolMetadata(
        name="order_change_address", category=CATEGORY_BUSINESS,
        description="修改当前用户某个订单的收货地址（需要用户确认）",
        read_only=False, timeout=15.0, risk="high",
        data_scope=DATA_SCOPE_OWN, requires_confirmation=True,
        required_permissions=["order.write"],
        side_effects=["order.address=CHANGED"],
    ),
    "customer_update_contact": ToolMetadata(
        name="customer_update_contact", category=CATEGORY_BUSINESS,
        description="更新当前用户的联系方式（需要用户确认）",
        read_only=False, timeout=15.0, risk="high",
        data_scope=DATA_SCOPE_OWN, requires_confirmation=True,
        required_permissions=["customer.write"],
        side_effects=["customer.contact=UPDATED"],
    ),
}

# 业务工具统一并入默认元数据表 —— 未显式登记的工具走这里兜底
DEFAULT_METADATA.update(BUSINESS_TOOL_METADATA)


class ToolRegistry:
    """工具注册表：持有工具实例 + 元数据，并按角色过滤。"""

    def __init__(self, tools: Iterable[Any] | None = None) -> None:
        self._tools: dict[str, Any] = {}
        self._metadata: dict[str, ToolMetadata] = {}
        for tool in tools or []:
            self.register(tool)

    # -- 注册 ---------------------------------------------------------------
    def register(self, tool: Any, metadata: ToolMetadata | None = None) -> None:
        name = getattr(tool, "name", None)
        if not name:
            raise ValueError("工具必须有 name")
        self._tools[name] = tool
        self._metadata[name] = metadata or DEFAULT_METADATA.get(name) or ToolMetadata(
            name=name, description=getattr(tool, "description", "") or ""
        )

    def register_metadata(self, metadata: ToolMetadata) -> None:
        """只登记元数据（工具实例后注册）。"""
        self._metadata[metadata.name] = metadata

    # -- 查询 ---------------------------------------------------------------
    def get(self, name: str) -> Any | None:
        return self._tools.get(name)

    def has(self, name: str) -> bool:
        return name in self._tools

    def metadata(self, name: str) -> ToolMetadata | None:
        return self._metadata.get(name)

    def names(self) -> list[str]:
        return list(self._tools.keys())

    def all_tools(self) -> list[Any]:
        return list(self._tools.values())

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    # -- 权限过滤 -----------------------------------------------------------
    def allowed_for_role(self, role: str = DEFAULT_ROLE) -> list[Any]:
        """当前角色允许使用的工具实例。

        判定规则（两级）：
        1. **显式策略**：工具名出现在 `ROLE_TOOLS[role]` 里 -> 允许；
        2. **未列入任何角色的工具**（自定义/第三方/测试工具）-> 按元数据的
           `min_role` 判定，保证注册表可扩展 —— 新加工具不会因为"忘了配角色表"
           就变成永远不可达。

        出现在别的角色但不在当前角色的工具 -> 拒绝（这是刻意的策略）。
        """
        listed_anywhere = set()
        for names in ROLE_TOOLS.values():
            listed_anywhere.update(names)

        allowed = ROLE_TOOLS.get(role, ROLE_TOOLS[DEFAULT_ROLE])
        result = []
        for name, tool in self._tools.items():
            if name in allowed:
                result.append(tool)
                continue
            if name in listed_anywhere:
                # 显式策略里没有它 -> 该角色不允许
                continue
            metadata = self._metadata.get(name)
            if metadata is None or role_at_least(role, metadata.min_role):
                result.append(tool)
        return result

    def denied_for_role(self, role: str = DEFAULT_ROLE) -> list[str]:
        """当前角色**不允许**的工具名（用于审计与调试）。"""
        allowed = {t.name for t in self.allowed_for_role(role)}
        return [name for name in self._tools if name not in allowed]

    def to_dict(self) -> dict[str, Any]:
        return {
            "tools": [self._metadata[name].to_dict() for name in self._tools if name in self._metadata],
            "roles": {role: list(tools) for role, tools in ROLE_TOOLS.items()},
        }
