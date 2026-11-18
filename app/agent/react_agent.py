"""ReAct 抽象层：一步 = think（推理）+ act（执行）。

第二阶段修复（第一阶段审查报告 C2/C3）：
原实现把 `step()` 里抛出的任何异常都吞掉，转成字符串返回并置 `state=FINISHED`，
导致"工具失败 = 整轮对话结束"，且失败原因从不回灌给模型，模型无法自我纠错。

新行为：
- 工具/模型异常被分类为 AgentError；
- 可恢复错误（网络/超时）由 Tool Executor 做有限重试（第三阶段）；
- 不可恢复错误（参数/权限/不存在）转成一条明确的 Observation 回灌给 memory，
  让模型自己判断"改参数重试"还是"换方案"；
- 只有 AgentError（取消/超步数）才真正终止任务。
"""
from __future__ import annotations

import logging
from abc import abstractmethod

from app.agent.base import BaseAgent
from app.agent.exceptions import AgentError, ErrorCategory, classify_exception
from app.agent.trace import StepKind, StepStatus
from app.schema import AgentState

logger = logging.getLogger(__name__)


class ReActAgent(BaseAgent):

    last_step_answer: str = ""

    async def step(self) -> str:
        self.last_step_answer = ""
        try:
            think_result = await self.think()
            if not think_result:
                if self.state != AgentState.WAITING_FOR_HUMAN:
                    self.state = AgentState.FINISHED
                return self.last_step_answer or "思考完成。"
            action_result = await self.act()
            if action_result is None:
                return ""
            return action_result
        except AgentError:
            # 取消/超限等控制类错误：向上抛，由 run/run_stream 统一收尾
            raise
        except Exception as exc:
            # 业务级异常：分类后回灌 Observation，让模型有机会调整方案，而不是终止对话
            error = classify_exception(exc)
            logger.warning("react step failed code=%s message=%s", error.code, error.message)
            self._feed_back_observation(error)
            return error.to_observation()

    def _feed_back_observation(self, error: AgentError) -> None:
        """把错误作为 tool 观察结果写回 memory，让下一轮推理能看到失败原因。"""
        self.update_memory("assistant", f"[执行异常] {error.message}")
        self.update_memory("user", error.to_observation())
        self.trace.record(
            StepKind.ERROR,
            status=StepStatus.FAILED,
            error_code=str(error.code),
            error_category=str(error.category),
            error_message=error.message,
        )

    @abstractmethod
    async def think(self) -> bool:
        """子类实现思考"""

    @abstractmethod
    async def act(self) -> str:
        """子类实现行动"""
