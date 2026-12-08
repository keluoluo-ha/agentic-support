"""Multi-Agent 基础设施与 Supervisor（阶段 5 / 6）。

模块
----
- `spec`         —— `AgentSpec` / `AgentRegistry`：业务 Agent 的声明式规格与注册表
- `result`       —— `AgentResult` / `PlanStep` / `PlanState`：协作数据结构
- `builder`      —— 按 `AgentSpec` 装配出可运行的业务 Agent
- `agent_as_tool`—— `AgentAsTool`：把业务 Agent 包装成工具交给父级调用
- `routing`      —— `RoutingDecision`：Supervisor 的结构化路由决策与解析器
- `supervisor`   —— `SupervisorAgent`：Multi-Agent 模式的调度者（阶段 6）
- `routing_eval` —— 路由准确率离线评测（阶段 6 验收）

阶段 7/8 补上具体业务 Agent（`CRMAgent` / `ProductAgent`）与写操作确认流程。
"""
from app.agents.result import (
    AgentResult,
    AgentStatus,
    PlanState,
    PlanStep,
    PlanStepStatus,
)
from app.agents.routing import (
    MODE_CLARIFY,
    MODE_DIRECT,
    MODE_MULTI,
    RoutingDecision,
    RoutingStep,
    parse_routing_decision,
)
from app.agents.spec import (
    AgentRegistry,
    AgentSpec,
    AgentSpecError,
    get_agent_registry,
)

__all__ = [
    "AgentRegistry",
    "AgentResult",
    "AgentSpec",
    "AgentSpecError",
    "AgentStatus",
    "MODE_CLARIFY",
    "MODE_DIRECT",
    "MODE_MULTI",
    "PlanState",
    "PlanStep",
    "PlanStepStatus",
    "RoutingDecision",
    "RoutingStep",
    "get_agent_registry",
    "parse_routing_decision",
]
