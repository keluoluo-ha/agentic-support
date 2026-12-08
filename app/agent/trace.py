"""Agent 执行轨迹（Trace）。

解决第一阶段审查报告 P0-1：当前项目没有任何执行轨迹，
导致"评测发现问题 → 定位哪一环出错"这一步无法进行。

设计约束（对应任务书第四阶段 4.3）：
- 只记录结构化执行决策、工具参数摘要、工具结果摘要和执行状态；
- **不记录模型私有思维链**（不存 reasoning / thinking 内容）；
- 敏感数据必须脱敏（API Key、密码、手机号、身份证、文件路径中的用户目录等）。

输出：一份可 JSON 序列化的 Trace，包含 task_id / step_id / 模型调用 / Skill 选择 /
工具调用状态 / 耗时 / 错误类型 / 最终任务状态 / Token 使用量。

落盘位置由调用方决定；默认只保存在内存，便于单测和在线调试。
"""
from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class StepKind(StrEnum):
    """轨迹条目类型。"""

    MODEL_CALL = "MODEL_CALL"       # 模型推理
    SKILL_SELECTION = "SKILL_SELECTION"  # Skill 选择
    TOOL_CALL = "TOOL_CALL"         # 工具调用
    MEMORY = "MEMORY"               # 记忆读写
    MEMORY_CONTEXT = "MEMORY_CONTEXT"  # 记忆上下文构建（画像 + 长期记忆）
    MEMORY_PERSIST = "MEMORY_PERSIST"  # 记忆写回（含治理结果，阶段 3.3）
    RAG = "RAG"                     # 检索
    LIFECYCLE = "LIFECYCLE"         # 任务开始/结束/取消
    ERROR = "ERROR"                 # 步骤级异常
    GUARDRAIL = "GUARDRAIL"         # 护栏拦截（阶段 4.7）
    # --- 阶段 5：Multi-Agent ---
    PLAN_UPDATED = "PLAN_UPDATED"   # 计划创建/修订（记录步骤类型）
    PLAN_STEP = "PLAN_STEP"         # 单个计划步骤的执行
    AGENT_DISPATCH = "AGENT_DISPATCH"  # 派发给子 Agent
    AGENT_RESULT = "AGENT_RESULT"   # 子 Agent 返回结果
    # --- 阶段 5：业务事件类型 ---
    # 与 business_audit_log 分开存储：这里是 Agent 的运行轨迹，
    # 那里是对外可审计的业务日志。
    CONFIRMATION_GRANTED = "CONFIRMATION_GRANTED"  # 用户确认了写操作
    TICKET_CREATED = "TICKET_CREATED"              # 建了工单
    HANDOFF = "HANDOFF"                            # 转人工


class BusinessEventKind(StrEnum):
    """业务事件类型（阶段 5.5）。

    这些是**业务语义**的事件，描述"系统做了什么"，与
    `StepKind` 的"执行过程"是两回事。

    单独列一个枚举而不是混进 `StepKind` 的理由：业务事件将来要
    对外暴露给业务系统（工单系统、坐席工作台），它们的语义要稳定，
    不能随着执行细节的调整而变。
    """

    PLAN_UPDATED = "PLAN_UPDATED"
    CONFIRMATION_GRANTED = "CONFIRMATION_GRANTED"
    TICKET_CREATED = "TICKET_CREATED"
    HANDOFF = "HANDOFF"


# 业务事件 -> 对应的 StepKind（业务事件在 Trace 里用各自的 StepKind 承载，
# 这样按 kind 过滤时能把业务事件单独筛出来）
_BUSINESS_EVENT_STEPS: dict[str, StepKind] = {
    BusinessEventKind.PLAN_UPDATED.value: StepKind.PLAN_UPDATED,
    BusinessEventKind.CONFIRMATION_GRANTED.value: StepKind.CONFIRMATION_GRANTED,
    BusinessEventKind.TICKET_CREATED.value: StepKind.TICKET_CREATED,
    BusinessEventKind.HANDOFF.value: StepKind.HANDOFF,
}


class StepStatus(StrEnum):
    OK = "OK"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    CANCELLED = "CANCELLED"


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------

_SECRET_KEYS = (
    "api_key", "apikey", "api-key", "secret", "password", "passwd", "pwd",
    "token", "access_key", "authorization", "cookie", "session",
)

# 形如 sk-xxxx / Bearer xxx 的令牌
_TOKEN_PATTERNS = [
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{8,}\b", re.IGNORECASE),
    re.compile(r"(?i)\b(?:amqp|postgres|mysql)://[^\s/@:]+:[^\s/@]+@"),
]

# 形如 手机号 / 身份证 / 银行卡
_PII_PATTERNS = [
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"),
    re.compile(r"(?<!\d)\d{16,19}(?!\d)"),
]


def redact_text(text: str | None) -> str:
    """对自由文本做脱敏：令牌、URL 里的口令、手机号/身份证/银行卡。"""
    if not text:
        return ""
    result = text
    for pattern in _TOKEN_PATTERNS:
        result = pattern.sub("[REDACTED]", result)
    for pattern in _PII_PATTERNS:
        result = pattern.sub("[REDACTED]", result)
    return result


def redact_mapping(payload: Any, _depth: int = 0) -> Any:
    """对结构化数据做脱敏。

    - 键名命中敏感词 -> 值替换为 [REDACTED]
    - 字符串值 -> 走 redact_text
    - 深度上限 6，防止递归炸弹
    """
    if _depth > 6:
        return "[TRUNCATED]"
    if isinstance(payload, dict):
        result: dict[str, Any] = {}
        for key, value in payload.items():
            if isinstance(key, str) and any(s in key.lower() for s in _SECRET_KEYS):
                result[key] = "[REDACTED]"
            else:
                result[key] = redact_mapping(value, _depth + 1)
        return result
    if isinstance(payload, (list, tuple)):
        return [redact_mapping(item, _depth + 1) for item in payload]
    if isinstance(payload, str):
        return redact_text(payload)
    return payload


def summarize_text(text: str | None, limit: int = 300) -> str:
    """结果摘要：脱敏 + 截断。Trace 里只留摘要，不留全文（全文在 memory 里）。"""
    if not text:
        return ""
    cleaned = redact_text(text).strip().replace("\r\n", "\n")
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + f"...[truncated {len(cleaned) - limit} chars]"


def hash_prompt(*parts: str | None) -> str:
    """计算提示词哈希（阶段 2）。

    用途：把哈希写进 Trace，让"这次执行用的是哪版提示词"可被事后核对。
    只存哈希**不存内容** —— 提示词内容可能含业务信息，
    存进 Trace 等于复制一份数据出去；哈希既能回答"变没变"，
    又不泄露内容。

    实现：SHA-256 前 16 位十六进制（64 bit，足够区分提示词版本，
    又不会让 Trace 变得臃肿）。
    """
    import hashlib

    digest = hashlib.sha256()
    for part in parts:
        digest.update((part or "").encode("utf-8"))
        digest.update(b"\x00")  # 分隔符，避免 "ab"+"c" 与 "a"+"bc" 撞哈希
    return digest.hexdigest()[:16]


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class TraceStep:
    """单个执行步骤的结构化轨迹。"""

    step_id: str
    kind: StepKind
    status: StepStatus = StepStatus.OK
    started_at: float = field(default_factory=time.time)
    elapsed_ms: float = 0.0
    # 模型调用
    model: str | None = None
    prompt_chars: int | None = None
    completion_chars: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    # 提示词哈希（阶段 2）：用于判断"这次执行用的提示词版本是否与上次一致"
    prompt_hash: str | None = None
    # Skill
    skill_name: str | None = None
    skill_version: str | None = None
    skill_reason: str | None = None
    # 工具
    tool_name: str | None = None
    tool_args_summary: str | None = None
    tool_result_summary: str | None = None
    tool_call_id: str | None = None
    attempt: int = 1
    # --- 阶段 5：计划记录 ---
    # 计划相关步骤（PLAN_UPDATED / PLAN_STEP / AGENT_DISPATCH / AGENT_RESULT）
    # 用这三个字段承载"步骤类型"与"计划版本"，避免为每种计划语义
    # 各开一个 TraceStep 字段。
    plan_step_id: str | None = None
    plan_step_type: str | None = None
    plan_version: int | None = None
    # 错误
    error_code: str | None = None
    error_category: str | None = None
    error_message: str | None = None
    # 其它
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = {
            "step_id": self.step_id,
            "kind": str(self.kind),
            "status": str(self.status),
            "started_at": self.started_at,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "model": self.model,
            "prompt_chars": self.prompt_chars,
            "completion_chars": self.completion_chars,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "prompt_hash": self.prompt_hash,
            "skill_name": self.skill_name,
            "skill_version": self.skill_version,
            "skill_reason": self.skill_reason,
            "tool_name": self.tool_name,
            "tool_args_summary": self.tool_args_summary,
            "tool_result_summary": self.tool_result_summary,
            "tool_call_id": self.tool_call_id,
            "attempt": self.attempt,
            "plan_step_id": self.plan_step_id,
            "plan_step_type": self.plan_step_type,
            "plan_version": self.plan_version,
            "error_code": self.error_code,
            "error_category": self.error_category,
            "error_message": self.error_message,
        }
        if self.extra:
            data["extra"] = redact_mapping(self.extra)
        return data


@dataclass
class AgentTrace:
    """一次 Agent 执行的完整轨迹。"""

    task_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    conversation_id: str | None = None
    user_id: str | None = None
    agent_name: str = "CustomerServiceAgent"
    # --- 阶段 5：Multi-Agent 层级 ---
    # root_task_id：根任务 ID。Single Agent 模式 == task_id；
    # Multi 模式由 Supervisor 向下传递，所有层级共享同一个值。
    # 按根任务聚合轨迹时用它（task_id 各不相同）。
    root_task_id: str | None = None
    # parent_task_id：父级任务的 task_id。根任务为 None。
    # 用于还原调用树。
    parent_task_id: str | None = None
    status: str = "RUNNING"
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    elapsed_ms: float = 0.0
    steps: list[TraceStep] = field(default_factory=list)
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_tokens: int = 0
    tool_call_count: int = 0
    tool_error_count: int = 0
    final_answer: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    selected_skills: list[str] = field(default_factory=list)
    # 会话角色（第五阶段 8.2）：决定本次执行可用哪些工具
    session_role: str = "customer"
    # 注入的记忆上下文长度（第六阶段）
    memory_context_chars: int = 0
    # 提示词哈希（阶段 3.1）：id -> hash，用于核对"这次用的是哪版提示词"
    prompt_hashes: dict[str, str] = field(default_factory=dict)
    _step_counter: int = 0

    # -- 生命周期 -----------------------------------------------------------
    def start(self) -> "AgentTrace":
        self.status = "RUNNING"
        self.started_at = time.time()
        return self

    def finish(self, status: str, *, error_code: str | None = None, error_message: str | None = None) -> None:
        self.status = status
        self.ended_at = time.time()
        self.elapsed_ms = round((self.ended_at - self.started_at) * 1000, 2)
        self.error_code = error_code
        self.error_message = redact_text(error_message) if error_message else None

    # -- 步骤 ---------------------------------------------------------------
    def next_step_id(self) -> str:
        self._step_counter += 1
        return f"{self.task_id[:8]}-s{self._step_counter:03d}"

    def add_step(self, step: TraceStep) -> TraceStep:
        self.steps.append(step)
        if step.total_tokens:
            self.total_tokens += step.total_tokens
        if step.prompt_tokens:
            self.total_prompt_tokens += step.prompt_tokens
        if step.completion_tokens:
            self.total_completion_tokens += step.completion_tokens
        if step.kind == StepKind.TOOL_CALL:
            self.tool_call_count += 1
            if step.status == StepStatus.FAILED:
                self.tool_error_count += 1
        return step

    def record(self, kind: StepKind, **kwargs: Any) -> TraceStep:
        """便捷方法：创建并登记一步。"""
        step = TraceStep(step_id=self.next_step_id(), kind=kind, **kwargs)
        return self.add_step(step)

    # -- 业务事件（阶段 5.5） -----------------------------------------------
    def record_business_event(
        self,
        event: BusinessEventKind,
        *,
        summary: str = "",
        status: StepStatus = StepStatus.OK,
        **extra: Any,
    ) -> TraceStep:
        """记录一个业务事件。

        业务事件（建工单、用户确认、转人工）与 `business_audit_log`
        **分开存储**：那里是对外可审计的业务日志，这里是 Agent 的运行轨迹。
        两者的写入时机、内容粒度、保留期都不同。

        统一走 `extra` 传业务字段（工单号、确认凭据 ID 等），
        写 Trace 前会做脱敏。
        """
        payload = dict(extra)
        if summary:
            payload["summary"] = summary
        return self.record(
            StepKind(event) if event in _BUSINESS_EVENT_STEPS else StepKind.LIFECYCLE,
            status=status,
            tool_name=event.value.lower(),
            extra=payload,
        )

    # -- 序列化 -------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "conversation_id": self.conversation_id,
            "user_id": self.user_id,
            "agent_name": self.agent_name,
            "root_task_id": self.root_task_id,
            "parent_task_id": self.parent_task_id,
            "status": self.status,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "elapsed_ms": self.elapsed_ms,
            "total_prompt_tokens": self.total_prompt_tokens,
            "total_completion_tokens": self.total_completion_tokens,
            "total_tokens": self.total_tokens,
            "tool_call_count": self.tool_call_count,
            "tool_error_count": self.tool_error_count,
            "selected_skills": list(self.selected_skills),
            "session_role": self.session_role,
            "memory_context_chars": self.memory_context_chars,
            "prompt_hashes": dict(self.prompt_hashes),
            "final_answer": summarize_text(self.final_answer, 500),
            "error_code": self.error_code,
            "error_message": self.error_message,
            "steps": [step.to_dict() for step in self.steps],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    def save(self, path: str | Path) -> Path:
        """落盘为 JSON 文件。"""
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(self.to_json(), encoding="utf-8")
        return destination

    # -- 便捷查询 -----------------------------------------------------------
    @property
    def failed_steps(self) -> list[TraceStep]:
        return [s for s in self.steps if s.status == StepStatus.FAILED]

    @property
    def tool_calls(self) -> list[TraceStep]:
        return [s for s in self.steps if s.kind == StepKind.TOOL_CALL]

    def summary(self) -> str:
        """人类可读的一行摘要。"""
        return (
            f"task={self.task_id} status={self.status} steps={len(self.steps)} "
            f"tool_calls={self.tool_call_count} tool_errors={self.tool_error_count} "
            f"tokens={self.total_tokens} elapsed_ms={self.elapsed_ms}"
        )
