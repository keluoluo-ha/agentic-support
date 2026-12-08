"""Multi-Agent 基础设施（阶段 5）。

模块
----
- `spec`         —— `AgentSpec` / `AgentRegistry`：业务 Agent 的声明式规格与注册表
- `result`       —— `AgentResult` / `PlanStep` / `PlanState`：协作数据结构
- `builder`      —— 按 `AgentSpec` 装配出可运行的业务 Agent
- `agent_as_tool`—— `AgentAsTool`：把业务 Agent 包装成工具交给父级调用

阶段 5 只交付**基础设施**，不含 Supervisor（阶段 6）、
业务 Agent 具体实现（阶段 7/8）。
"""
from app.agents.result import (
    AgentResult,
    AgentStatus,
    PlanState,
    PlanStep,
    PlanStepStatus,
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
    "PlanState",
    "PlanStep",
    "PlanStepStatus",
    "get_agent_registry",
]
