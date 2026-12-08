"""业务 Agent 的构建器：按 `AgentSpec` 装配出一个可运行的 Agent（阶段 5.3）。

`AgentSpec` 是**声明**（这个 Agent 应该长什么样），
本模块负责把声明变成**实例**（真正能跑的 Agent 对象）。

为什么单独一个模块
------------------
阶段 6 的 Supervisor 需要"按名字造一个业务 Agent"；
阶段 7/8 会新增 `CRMAgent` / `OrderFulfilmentAgent` / `ProductAgent`。
如果每个业务 Agent 都写一个自己的 `__init__`，Supervisor 就得维护一张
"名字 -> 类"的分发表（又一处 isinstance 地狱）。

这里统一走 `AgentSpec` -> `AgentConfig` -> `AgentFactory` 的链路：

    AgentSpec.tools        -> AgentConfig.tool_names
    AgentSpec.prompt_ids   -> AgentConfig.*_prompt_id
    AgentSpec.limits       -> AgentConfig.limits
    AgentSpec.model        -> 覆盖模型名

好处：**新增一个业务 Agent 只需要加一个 YAML**，不改 Supervisor、不改工厂。

**注意**：本模块不引入新的 Agent 基类 —— 业务 Agent 复用现有的
`CustomerServiceAgent`（它本身就是通用的 ToolCallAgent）。
阶段 7/8 如果需要专用 Agent 类，可以给 `AgentSpec` 加一个
`class_path` 字段做可选覆盖，默认仍走通用装配。
"""
from __future__ import annotations

import logging
from typing import Any

from app.agents.spec import AgentSpec
from app.agent.harness import HarnessLimits

logger = logging.getLogger(__name__)


def build_harness_limits(spec: AgentSpec) -> HarnessLimits | None:
    """从 Spec 的 `limits` 字段构造 `HarnessLimits`。

    `limits` 里的键与 `HarnessLimits` 字段同名；未知键忽略（记 warning），
    避免 YAML 里写错一个键就让整个 Agent 起不来。
    """
    if not spec.limits:
        return None
    known = {"max_steps", "max_tool_calls", "tool_timeout", "total_timeout",
             "max_retries", "retry_base_delay"}
    kwargs: dict[str, Any] = {}
    for key, value in spec.limits.items():
        if key not in known:
            logger.warning("unknown limit key ignored agent=%s key=%s", spec.name, key)
            continue
        kwargs[key] = value
    if not kwargs:
        return None
    try:
        return HarnessLimits(**kwargs).validate()
    except ValueError:
        logger.exception("invalid limits for agent=%s", spec.name)
        return None


def build_business_agent(
    spec: AgentSpec,
    *,
    role: str = "customer",
    llm: Any | None = None,
    use_skill_llm: bool = False,
) -> Any:
    """按 Spec 装配一个业务 Agent 实例。

    参数
        spec:          业务 Agent 规格
        role:          会话角色（决定工具可见性）
        llm:           模型客户端（None = 用默认）
        use_skill_llm: 是否允许 Skill 选择走 LLM 通道。

    返回
        装配好的 Agent（当前实现是 `CustomerServiceAgent`）。
    """
    from app.agent.factory import AgentConfig, AgentFactory

    prompt_ids = spec.prompt_ids or {}
    config = AgentConfig(
        role=role,
        tool_names=tuple(spec.tools) if spec.tools else (),
        system_prompt_id=prompt_ids.get("system", "customer_service.system"),
        next_step_prompt_id=prompt_ids.get("next_step", "customer_service.next_step"),
        rereading_prompt_id=prompt_ids.get("rereading", "customer_service.rereading"),
        # 业务 Agent 不接 Skill 系统：Skill 是"同一业务内的操作指南"，
        # 而 Multi-Agent 的分工粒度是"业务域"，两者叠加会让路由语义混乱。
        skill_root=None,
        use_skill_llm=use_skill_llm,
        limits=build_harness_limits(spec),
    )

    factory = AgentFactory(config)
    agent = factory.create()

    # 注入模型（Spec 指定了模型才覆盖）
    if spec.model:
        try:
            from app import config as app_config
            from app.llm import LLM

            agent.llm = LLM(model=spec.model)
        except Exception:
            logger.exception("override model failed agent=%s", spec.name)
    if llm is not None:
        agent.llm = llm

    agent.name = spec.name
    return agent
