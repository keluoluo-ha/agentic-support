"""Supervisor 的路由决策结构（阶段 6.1）。

为什么必须是**结构化**的
------------------------
任务书要求："一次模型调用输出**结构化的路由决策**（目标 Agent、任务说明、
依赖、是否需要追问），不是自由文本"。

自由文本的问题是：模型说"我打算让订单助手查一下物流"，程序怎么知道
"订单助手"对应哪个 Agent、"查一下物流"是传给它的任务说明？
只能靠正则猜 —— 猜错就派错人，而**派错人比不派更糟**
（用户看到的是"查错了订单"而不是"没查到"）。

所以路由决策用**固定的 JSON 结构**：

```json
{
  "mode": "multi",
  "steps": [
    {"agent": "OrderFulfilmentAgent", "task": "查一下订单 SO2026120110001 的状态",
     "depends_on": []}
  ],
  "need_clarify": false,
  "clarify_question": ""
}
```

模型输出这个 JSON，程序解析它。解析失败 → 降级到规则路由（见 `SupervisorAgent`）。

字段
----
mode:              "multi" | "direct" | "clarify"
steps:             计划步骤（空 = 直接回复）
need_clarify:      是否需要向用户追问
clarify_question:  追问内容

`step.agent` 用的是 **`AgentSpec.name`**（如 `OrderFulfilmentAgent`），
不是工具名 —— 工具名是 `delegate_to_order_fulfilment_agent`，
那是执行细节，路由时不该让模型关心。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

# 路由模式
MODE_DIRECT = "direct"      # 不需要子 Agent，直接回答
MODE_MULTI = "multi"        # 需要调度子 Agent
MODE_CLARIFY = "clarify"    # 信息不足，先追问用户

VALID_MODES = (MODE_DIRECT, MODE_MULTI, MODE_CLARIFY)


@dataclass
class RoutingStep:
    """计划里的一步（来自模型的路由决策）。"""

    agent: str = ""
    task: str = ""
    depends_on: list[int] = field(default_factory=list)
    # 步骤 ID（模型返回的是下标，这里转成稳定的字符串 ID）
    step_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "task": self.task,
            "depends_on": list(self.depends_on),
            "step_id": self.step_id,
        }


@dataclass
class RoutingDecision:
    """一次路由决策的结果。"""

    mode: str = MODE_DIRECT
    steps: list[RoutingStep] = field(default_factory=list)
    need_clarify: bool = False
    clarify_question: str = ""
    # 直接回答时模型给出的回复内容（mode=direct 时用）
    direct_answer: str = ""
    # 解析来源：llm | rule | fallback
    channel: str = "llm"
    reason: str = ""
    raw_output: str = ""

    @property
    def is_empty(self) -> bool:
        """计划为空 —— Supervisor 直接回答，不调度任何子 Agent。"""
        return not self.steps

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "steps": [s.to_dict() for s in self.steps],
            "need_clarify": self.need_clarify,
            "clarify_question": self.clarify_question,
            "direct_answer": self.direct_answer,
            "channel": self.channel,
            "reason": self.reason,
        }

    def to_prompt_text(self) -> str:
        """给模型看的计划摘要（写进 Trace / SSE 事件）。"""
        if not self.steps:
            return self.direct_answer or self.clarify_question or "（无计划）"
        lines = []
        for index, step in enumerate(self.steps):
            deps = f"，依赖第 {step.depends_on} 步" if step.depends_on else ""
            lines.append(f"{index + 1}. [{step.agent}] {step.task}{deps}")
        return "\n".join(lines)


def _strip_code_fence(text: str) -> str:
    """去掉模型可能加的 ```json 围栏。"""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    return stripped.strip()


def _extract_json(text: str) -> str | None:
    """从模型输出里抠出 JSON 对象。

    模型经常在 JSON 前后加解释文字（"好的，我的计划是：\\n{...}"），
    所以不能假设输出就是纯 JSON。
    """
    text = _strip_code_fence(text)
    if not text:
        return None
    # 直接解析
    try:
        json.loads(text)
        return text
    except (json.JSONDecodeError, TypeError):
        pass
    # 找第一个 { 到最后一个 } 之间的内容
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    candidate = text[start:end + 1]
    try:
        json.loads(candidate)
    except (json.JSONDecodeError, TypeError):
        return None
    return candidate


def parse_routing_decision(text: str) -> RoutingDecision | None:
    """把模型输出解析成 `RoutingDecision`。

    **解析失败返回 None** —— 调用方据此降级到规则路由。
    不做"尽力而为的修补"：半解析出来的计划可能派错 Agent，
    那比走规则路由更糟。
    """
    raw_json = _extract_json(text)
    if raw_json is None:
        return None
    try:
        data = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None

    mode = str(data.get("mode", MODE_DIRECT)).strip()
    if mode not in VALID_MODES:
        mode = MODE_DIRECT

    steps: list[RoutingStep] = []
    raw_steps = data.get("steps") or []
    if isinstance(raw_steps, list):
        for index, item in enumerate(raw_steps):
            if not isinstance(item, dict):
                continue
            agent = str(item.get("agent", "")).strip()
            task = str(item.get("task", "")).strip()
            if not agent:
                # 没有 agent 的步骤没法执行 —— 整条计划作废
                return None
            depends = item.get("depends_on") or []
            if not isinstance(depends, list):
                depends = []
            deps = [int(d) for d in depends if isinstance(d, (int, float, str)) and str(d).strip().isdigit()]
            steps.append(RoutingStep(
                agent=agent,
                task=task,
                depends_on=deps,
                step_id=f"s{index + 1}",
            ))

    need_clarify = bool(data.get("need_clarify", False))
    clarify_question = str(data.get("clarify_question", "")).strip()

    # 一致性修正：模型说"需要追问"但没给问题，或给了步骤又说不用追问
    if need_clarify and not clarify_question:
        need_clarify = False
    if steps and need_clarify:
        need_clarify = False
    if not steps and not need_clarify and mode == MODE_MULTI:
        mode = MODE_DIRECT

    return RoutingDecision(
        mode=mode,
        steps=steps,
        need_clarify=need_clarify,
        clarify_question=clarify_question,
        direct_answer=str(data.get("direct_answer", "")).strip(),
        channel="llm",
        reason="模型结构化路由",
        raw_output=text,
    )


def decision_to_prompt(decision: RoutingDecision) -> str:
    """把路由决策转成可读文本（用于 Trace / 事件）。"""
    return decision.to_prompt_text()
