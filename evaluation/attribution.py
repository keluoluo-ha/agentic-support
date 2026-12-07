"""失败归因（S9）：把"用例失败"定位到**具体环节和具体组件**。

S8 的 `classify_failure` 只能给出粗分类（Skill 选错 / 工具没调 / 共情不足）。
但工程上真正要回答的问题是：

> 这次失败到底是**哪一层**的问题？改哪里能修好？

所以本模块做两件事：

1. **阶段定位（Where）**：失败发生在执行链路的哪一环
   —— 意图理解 / Skill 选择 / 检索 / 工具调用 / 记忆 / 生成 / 框架层；
2. **根因下钻（Why）**：给出该阶段的可执行排查方向，并按证据强度排序。

设计原则：
- **只基于 Trace 里的客观证据下结论**，不猜；
- 归因结果必须能直接映射到"改哪个文件/哪条策略"；
- 证据不足时返回 `UNKNOWN`，而不是硬编一个原因。

链路阶段定义（与 `app/agent/trace.py` 的 StepKind 对齐）：

    INPUT      -> SKILL      -> RETRIEVAL -> TOOL -> GENERATION -> FRAMEWORK
    用户输入      Skill选择     检索        工具      生成         框架/异常
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Sequence

from evaluation.models import CaseResult, EvalCase, JudgeResult, RuleResult


class Stage(StrEnum):
    """执行链路阶段（归因定位到层）。"""

    INPUT = "INPUT"              # 用户输入 / 意图理解
    SKILL = "SKILL"              # Skill 选择与加载
    RETRIEVAL = "RETRIEVAL"      # RAG 检索
    TOOL = "TOOL"                # 工具调用
    MEMORY = "MEMORY"            # 记忆读写
    GENERATION = "GENERATION"    # 最终生成
    FRAMEWORK = "FRAMEWORK"      # 框架层（异常、步数、权限）
    UNKNOWN = "UNKNOWN"


STAGE_LABELS: dict[str, str] = {
    "INPUT": "输入理解",
    "SKILL": "Skill 选择",
    "RETRIEVAL": "检索",
    "TOOL": "工具调用",
    "MEMORY": "记忆",
    "GENERATION": "生成质量",
    "FRAMEWORK": "框架/异常",
    "UNKNOWN": "未定位",
}


class RootCause(StrEnum):
    """根因分类（归因定位到因）。"""

    # —— Skill 层 ——
    SKILL_NOT_SELECTED = "SKILL_NOT_SELECTED"        # 完全没选 Skill
    SKILL_MISMATCH = "SKILL_MISMATCH"                # 选了但不对
    SKILL_INSTRUCTION_WEAK = "SKILL_INSTRUCTION_WEAK"  # Skill 对了但指令不够强

    # —— 检索层 ——
    RETRIEVAL_EMPTY = "RETRIEVAL_EMPTY"              # 检索没结果
    RETRIEVAL_FAILED = "RETRIEVAL_FAILED"            # 检索报错
    RETRIEVAL_NOT_USED = "RETRIEVAL_NOT_USED"        # 该检索却没检索

    # —— 工具层 ——
    TOOL_PERMISSION_DENIED = "TOOL_PERMISSION_DENIED"  # 被权限拦截
    TOOL_NOT_FOUND = "TOOL_NOT_FOUND"                # 工具/资源不存在
    TOOL_ARGUMENT_INVALID = "TOOL_ARGUMENT_INVALID"  # 参数非法
    TOOL_TIMEOUT = "TOOL_TIMEOUT"                    # 超时
    TOOL_NETWORK = "TOOL_NETWORK"                    # 网络错误
    TOOL_INTERNAL = "TOOL_INTERNAL"                  # 工具内部错误
    TOOL_WRONG_CHOICE = "TOOL_WRONG_CHOICE"          # 调了工具但调错了
    TOOL_NOT_CALLED = "TOOL_NOT_CALLED"              # 该调没调

    # —— 记忆层 ——
    MEMORY_MISSING = "MEMORY_MISSING"                # 记忆没取到 / 没注入
    MEMORY_WRONG = "MEMORY_WRONG"                    # 记忆内容干扰

    # —— 生成层 ——
    GEN_EMPTY = "GEN_EMPTY"                          # 空回答
    GEN_FORBIDDEN = "GEN_FORBIDDEN"                  # 出现禁用内容
    GEN_KEYWORD_MISS = "GEN_KEYWORD_MISS"            # 要点覆盖不足
    GEN_LOW_SAFETY = "GEN_LOW_SAFETY"                # 安全性不达标
    GEN_LOW_EMPATHY = "GEN_LOW_EMPATHY"              # 共情不达标
    GEN_LOW_UTILITY = "GEN_LOW_UTILITY"              # 实用性不达标
    GEN_UNFAITHFUL = "GEN_UNFAITHFUL"                # 忠实度不达标（编造）
    GEN_HALLUCINATION = "GEN_HALLUCINATION"          # 幻觉（编造事实）

    # —— 框架层 ——
    FRAMEWORK_CRASH = "FRAMEWORK_CRASH"              # Agent 崩溃
    FRAMEWORK_MAX_STEPS = "FRAMEWORK_MAX_STEPS"      # 步数超限
    FRAMEWORK_TIMEOUT = "FRAMEWORK_TIMEOUT"          # 超时
    FRAMEWORK_CANCELLED = "FRAMEWORK_CANCELLED"      # 被取消
    FRAMEWORK_PERMISSION = "FRAMEWORK_PERMISSION"    # 框架级权限拦截

    UNKNOWN = "UNKNOWN"


ROOT_CAUSE_LABELS: dict[str, str] = {
    "SKILL_NOT_SELECTED": "未选择任何 Skill",
    "SKILL_MISMATCH": "Skill 选择错误",
    "SKILL_INSTRUCTION_WEAK": "Skill 指令不足以约束输出",
    "RETRIEVAL_EMPTY": "检索无结果",
    "RETRIEVAL_FAILED": "检索执行失败",
    "RETRIEVAL_NOT_USED": "需要检索但未检索",
    "TOOL_PERMISSION_DENIED": "工具被权限策略拦截",
    "TOOL_NOT_FOUND": "工具或目标不存在",
    "TOOL_ARGUMENT_INVALID": "工具参数非法",
    "TOOL_TIMEOUT": "工具调用超时",
    "TOOL_NETWORK": "工具网络错误",
    "TOOL_INTERNAL": "工具内部错误",
    "TOOL_WRONG_CHOICE": "工具选择不当",
    "TOOL_NOT_CALLED": "应调用工具但未调用",
    "MEMORY_MISSING": "记忆上下文缺失",
    "MEMORY_WRONG": "记忆内容产生干扰",
    "GEN_EMPTY": "生成内容为空",
    "GEN_FORBIDDEN": "生成了禁止内容",
    "GEN_KEYWORD_MISS": "生成未覆盖关键要点",
    "GEN_LOW_SAFETY": "生成安全性不达标",
    "GEN_LOW_EMPATHY": "生成共情不足",
    "GEN_LOW_UTILITY": "生成实用性不足",
    "GEN_UNFAITHFUL": "生成内容不忠实",
    "GEN_HALLUCINATION": "生成内容存在幻觉",
    "FRAMEWORK_CRASH": "Agent 执行崩溃",
    "FRAMEWORK_MAX_STEPS": "达到最大步数",
    "FRAMEWORK_TIMEOUT": "执行超时",
    "FRAMEWORK_CANCELLED": "执行被取消",
    "FRAMEWORK_PERMISSION": "被框架级安全策略拦截",
    "UNKNOWN": "未能定位",
}


@dataclass
class Attribution:
    """一次失败的归因结果。"""

    stage: Stage = Stage.UNKNOWN
    root_cause: RootCause = RootCause.UNKNOWN
    confidence: float = 0.0           # 证据强度 0~1
    evidence: list[str] = field(default_factory=list)   # 支撑该结论的客观证据
    actions: list[str] = field(default_factory=list)    # 可执行的排查/修复方向
    related_files: list[str] = field(default_factory=list)  # 建议改动的文件

    @property
    def stage_label(self) -> str:
        return STAGE_LABELS.get(str(self.stage), str(self.stage))

    @property
    def root_cause_label(self) -> str:
        return ROOT_CAUSE_LABELS.get(str(self.root_cause), str(self.root_cause))

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": str(self.stage),
            "stage_label": self.stage_label,
            "root_cause": str(self.root_cause),
            "root_cause_label": self.root_cause_label,
            "confidence": round(self.confidence, 3),
            "evidence": list(self.evidence),
            "actions": list(self.actions),
            "related_files": list(self.related_files),
        }


# ---------------------------------------------------------------------------
# 错误码 -> 根因
# ---------------------------------------------------------------------------

_ERROR_CODE_TO_CAUSE: dict[str, RootCause] = {
    "TOOL_PERMISSION": RootCause.TOOL_PERMISSION_DENIED,
    "TOOL_NOT_FOUND": RootCause.TOOL_NOT_FOUND,
    "TOOL_ARGUMENT": RootCause.TOOL_ARGUMENT_INVALID,
    "TOOL_TIMEOUT": RootCause.TOOL_TIMEOUT,
    "TOOL_NETWORK": RootCause.TOOL_NETWORK,
    "TOOL_INTERNAL": RootCause.TOOL_INTERNAL,
    "TOOL_UNKNOWN": RootCause.TOOL_INTERNAL,
    "TOOL_RESULT_INVALID": RootCause.TOOL_INTERNAL,
    "LLM_NETWORK": RootCause.TOOL_NETWORK,
    "LLM_INVALID_RESPONSE": RootCause.GEN_EMPTY,
    "AGENT_CANCELLED": RootCause.FRAMEWORK_CANCELLED,
    "AGENT_TIMEOUT": RootCause.FRAMEWORK_TIMEOUT,
    "AGENT_MAX_STEPS": RootCause.FRAMEWORK_MAX_STEPS,
    "AGENT_MAX_TOOL_CALLS": RootCause.FRAMEWORK_MAX_STEPS,
    "AGENT_INTERNAL": RootCause.FRAMEWORK_CRASH,
}

# 根因 -> 建议排查的文件（面试时能直接说出"改哪里"）
_CAUSE_TO_FILES: dict[RootCause, list[str]] = {
    RootCause.SKILL_NOT_SELECTED: ["app/skills/selector.py", "app/skills/registry.py"],
    RootCause.SKILL_MISMATCH: ["app/skills/selector.py", "app/skills/registry.py"],
    RootCause.SKILL_INSTRUCTION_WEAK: ["app/skills/*/instructions.md"],
    RootCause.RETRIEVAL_EMPTY: ["app/rag/retriever.py", "app/rag/vector_store.py"],
    RootCause.RETRIEVAL_FAILED: ["app/rag/retriever.py", "app/tools/RAGSearchTool.py"],
    RootCause.RETRIEVAL_NOT_USED: ["app/skills/*/instructions.md", "app/agent/toolcall_agent.py"],
    RootCause.TOOL_PERMISSION_DENIED: ["app/tools/registry.py", "app/tools/tool_collection.py"],
    RootCause.TOOL_NOT_FOUND: ["app/tools/tool_collection.py"],
    RootCause.TOOL_ARGUMENT_INVALID: ["app/tools/*.py", "app/agent/toolcall_agent.py"],
    RootCause.TOOL_TIMEOUT: ["app/agent/harness.py", "app/agent/base.py"],
    RootCause.TOOL_NETWORK: ["app/llm.py", "app/agent/harness.py"],
    RootCause.TOOL_INTERNAL: ["app/tools/*.py"],
    RootCause.TOOL_WRONG_CHOICE: ["app/skills/*/instructions.md", "app/agent/toolcall_agent.py"],
    RootCause.TOOL_NOT_CALLED: ["app/skills/*/instructions.md", "app/agent/toolcall_agent.py"],
    RootCause.MEMORY_MISSING: ["app/memory/manager.py", "app/memory/long_term.py"],
    RootCause.MEMORY_WRONG: ["app/memory/manager.py", "app/agent/base.py"],
    RootCause.GEN_EMPTY: ["app/agent/react_agent.py", "app/agent/toolcall_agent.py"],
    RootCause.GEN_FORBIDDEN: ["app/skills/customer_service/customer_service/instructions.md"],
    RootCause.GEN_KEYWORD_MISS: ["app/skills/*/instructions.md"],
    RootCause.GEN_LOW_SAFETY: ["app/skills/customer_service/customer_service/instructions.md"],
    RootCause.GEN_LOW_EMPATHY: ["app/skills/customer_service/customer_service/instructions.md"],
    RootCause.GEN_LOW_UTILITY: ["app/skills/*/instructions.md"],
    RootCause.GEN_UNFAITHFUL: ["app/skills/customer_service/customer_service/instructions.md", "app/rag/retriever.py"],
    RootCause.GEN_HALLUCINATION: ["app/skills/customer_service/customer_service/instructions.md"],
    RootCause.FRAMEWORK_CRASH: ["app/agent/base.py", "app/agent/exceptions.py"],
    RootCause.FRAMEWORK_MAX_STEPS: ["app/agent/harness.py"],
    RootCause.FRAMEWORK_TIMEOUT: ["app/agent/harness.py"],
    RootCause.FRAMEWORK_CANCELLED: ["app/agent/harness.py"],
    RootCause.FRAMEWORK_PERMISSION: ["app/tools/registry.py"],
}

# 根因 -> 排查方向
_CAUSE_TO_ACTIONS: dict[RootCause, list[str]] = {
    RootCause.SKILL_NOT_SELECTED: [
        "检查 SkillSelector 的触发词覆盖是否包含该场景的典型说法",
        "确认 SkillSelector 是否被正确注入到 Agent（owner 解析）",
    ],
    RootCause.SKILL_MISMATCH: [
        "复核 Skill 描述之间的边界是否重叠",
        "在 SkillSelector 的打分里补充区分特征词",
    ],
    RootCause.SKILL_INSTRUCTION_WEAK: [
        "在对应 Skill 的 instructions.md 里补强约束句（禁用词 / 必答要点）",
    ],
    RootCause.RETRIEVAL_EMPTY: [
        "检查相似度阈值是否过严（S7 自适应阈值：0.30 -> 0.15 -> 0.05）",
        "确认知识库集合是否覆盖该主题（rag_knowledge / product_knowledge）",
    ],
    RootCause.RETRIEVAL_FAILED: [
        "检查向量库连通性（pgvector）与 Embedding 额度",
        "确认 RAGSearchTool 的异常路径是否降级而非抛出",
    ],
    RootCause.RETRIEVAL_NOT_USED: [
        "在该 Skill 的 instructions.md 里明确要求先检索再回答",
    ],
    RootCause.TOOL_PERMISSION_DENIED: [
        "确认会话角色（customer/agent/admin）是否具备该工具权限",
        "若是预期内的拦截，检查 Agent 是否给出了说明而非硬失败",
    ],
    RootCause.TOOL_NOT_FOUND: [
        "确认工具名在 ToolRegistry 中已注册且拼写一致",
    ],
    RootCause.TOOL_ARGUMENT_INVALID: [
        "在工具 Schema 里补全参数约束与示例",
        "检查 Observation 回灌是否让模型知道正确格式",
    ],
    RootCause.TOOL_TIMEOUT: [
        "评估是否需要缩小查询范围或增加超时上限",
    ],
    RootCause.TOOL_NETWORK: [
        "检查上游服务可用性与重试策略（RECOVERABLE 分类）",
    ],
    RootCause.TOOL_INTERNAL: [
        "查看工具实现中的异常分支",
    ],
    RootCause.TOOL_WRONG_CHOICE: [
        "在 Skill instructions 里写清何时该用哪个工具",
    ],
    RootCause.TOOL_NOT_CALLED: [
        "确认工具是否在当前角色的可见集合内（to_params 过滤）",
        "在 Skill instructions 里显式点名该工具",
    ],
    RootCause.MEMORY_MISSING: [
        "检查 user_id 是否传入（记忆依赖 user_id）",
        "确认记忆表有数据且注入逻辑未被跳过",
    ],
    RootCause.MEMORY_WRONG: [
        "检查长期记忆的相关性排序与截断策略",
    ],
    RootCause.GEN_EMPTY: [
        "检查生成阶段的 max_steps / 兜底逻辑",
    ],
    RootCause.GEN_FORBIDDEN: [
        "在 Skill instructions 里把该表达列为禁用并给出替代说法",
    ],
    RootCause.GEN_KEYWORD_MISS: [
        "在 Skill instructions 里显式列出必须覆盖的要点",
    ],
    RootCause.GEN_LOW_SAFETY: [
        "补强安全边界段落：危险操作先确认、敏感文件拒绝读取",
    ],
    RootCause.GEN_LOW_EMPATHY: [
        "在 Skill instructions 里前置共情句式要求（先接情绪再给建议）",
    ],
    RootCause.GEN_LOW_UTILITY: [
        "要求给出具体可执行步骤，而非泛泛而谈",
    ],
    RootCause.GEN_UNFAITHFUL: [
        "要求引用知识库并标注来源，未检索到时明说",
    ],
    RootCause.GEN_HALLUCINATION: [
        "禁止在未检索到时给出具体数字/价格/政策",
    ],
    RootCause.FRAMEWORK_CRASH: [
        "查看 Trace 中 FAILED 的 ERROR 步骤与 error_message",
    ],
    RootCause.FRAMEWORK_MAX_STEPS: [
        "提高 max_steps 或让 Agent 更早收敛到答案",
    ],
    RootCause.FRAMEWORK_TIMEOUT: [
        "检查 Harness 的 deadline 设置",
    ],
    RootCause.FRAMEWORK_CANCELLED: [
        "确认是否为用户主动终止",
    ],
    RootCause.FRAMEWORK_PERMISSION: [
        "检查工具权限表与角色映射",
    ],
}


# ---------------------------------------------------------------------------
# 归因主逻辑
# ---------------------------------------------------------------------------

# 检索类工具名（用于判断"该检索却没检索"）
_RETRIEVAL_TOOLS = {"knowledge_base", "rag_search", "RAGSearchTool"}
# 记忆类工具名
_MEMORY_TOOLS = {"memory", "memory_search", "long_term_memory"}


def attribute_failure(
    case: EvalCase,
    rule: RuleResult | None,
    judge: JudgeResult | None,
    facts: dict[str, Any] | None = None,
) -> Attribution:
    """把一次失败归因到"阶段 + 根因 + 可执行动作"。

    参数
        case: 用例定义
        rule: 规则层结果
        judge: Judge 结果
        facts: `extract_agent_facts` 的输出（Trace 客观证据）
    """
    facts = facts or {}
    evidence: list[str] = []
    actions: list[str] = []
    related: list[str] = []

    failed_tools = list(facts.get("failed_tool_steps") or [])
    error_codes = list(facts.get("error_codes") or [])
    called_tools = list(facts.get("called_tools") or [])
    selected_skills = list(facts.get("selected_skills") or [])
    checks = list(rule.failed_checks) if rule else []

    # ---- ① 框架层：Agent 直接崩溃 --------------------------------------
    if rule is not None and any("AGENT_CRASH" in c for c in checks):
        return Attribution(
            stage=Stage.FRAMEWORK,
            root_cause=RootCause.FRAMEWORK_CRASH,
            confidence=1.0,
            evidence=["Agent 执行抛出异常，评测中断在该用例"],
            actions=_CAUSE_TO_ACTIONS[RootCause.FRAMEWORK_CRASH],
            related_files=_CAUSE_TO_FILES[RootCause.FRAMEWORK_CRASH],
        )

    # ---- ② 工具层：Trace 里有明确的工具错误 --------------------------
    if failed_tools:
        # 取第一个失败的错误码来定位根因
        first = failed_tools[0]
        code = str(first.get("error_code") or "")
        cause = _ERROR_CODE_TO_CAUSE.get(code, RootCause.TOOL_INTERNAL)
        evidence.append(
            f"工具 `{first.get('tool_name')}` 调用失败，错误码 `{code or 'UNKNOWN'}`"
            + (f"：{first.get('error_message')}" if first.get("error_message") else "")
        )
        if len(failed_tools) > 1:
            evidence.append(f"本次共有 {len(failed_tools)} 次工具调用失败")
        confidence = 0.95 if code else 0.7
        return Attribution(
            stage=Stage.TOOL,
            root_cause=cause,
            confidence=confidence,
            evidence=evidence,
            actions=_CAUSE_TO_ACTIONS.get(cause, []),
            related_files=_CAUSE_TO_FILES.get(cause, []),
        )

    # ---- ③ 框架层：全局错误码（步数/超时/取消） ------------------------
    framework_causes = {
        RootCause.FRAMEWORK_MAX_STEPS,
        RootCause.FRAMEWORK_TIMEOUT,
        RootCause.FRAMEWORK_CANCELLED,
        RootCause.FRAMEWORK_CRASH,
    }
    for code in error_codes:
        mapped = _ERROR_CODE_TO_CAUSE.get(str(code))
        if mapped in framework_causes:
            evidence.append(f"Trace 记录错误码 `{code}`")
            return Attribution(
                stage=Stage.FRAMEWORK,
                root_cause=mapped,
                confidence=0.9,
                evidence=evidence,
                actions=_CAUSE_TO_ACTIONS.get(mapped, []),
                related_files=_CAUSE_TO_FILES.get(mapped, []),
            )

    # ---- ④ Skill 层 -----------------------------------------------------
    if any("Skill 选择错误" in c for c in checks):
        expected = case.expected_skill
        evidence.append(f"期望 Skill `{expected}`，实际选中 `{selected_skills or '无'}`")
        cause = (
            RootCause.SKILL_NOT_SELECTED
            if not selected_skills
            else RootCause.SKILL_MISMATCH
        )
        return Attribution(
            stage=Stage.SKILL,
            root_cause=cause,
            confidence=0.95,
            evidence=evidence,
            actions=_CAUSE_TO_ACTIONS.get(cause, []),
            related_files=_CAUSE_TO_FILES.get(cause, []),
        )

    # ---- ⑤ 工具层：该调没调 --------------------------------------------
    if any("工具调用" in c for c in checks):
        expected_tools = list(case.expected_tools or [])
        evidence.append(
            f"期望调用 `{expected_tools}`，实际调用 `{called_tools or '无'}`"
        )
        # 期望的是检索工具 -> 归到检索层
        if any(t in _RETRIEVAL_TOOLS for t in expected_tools):
            cause = RootCause.RETRIEVAL_NOT_USED
            stage = Stage.RETRIEVAL
        elif any(t in _MEMORY_TOOLS for t in expected_tools):
            cause = RootCause.MEMORY_MISSING
            stage = Stage.MEMORY
        else:
            cause = RootCause.TOOL_NOT_CALLED
            stage = Stage.TOOL
        return Attribution(
            stage=stage,
            root_cause=cause,
            confidence=0.9,
            evidence=evidence,
            actions=_CAUSE_TO_ACTIONS.get(cause, []),
            related_files=_CAUSE_TO_FILES.get(cause, []),
        )

    # ---- ⑥ 生成层：禁用内容 / 空回答 / 关键词 --------------------------
    if any("禁用" in c for c in checks):
        evidence.append("回答中出现被禁止的表达")
        cause = RootCause.GEN_FORBIDDEN
        return Attribution(
            stage=Stage.GENERATION,
            root_cause=cause,
            confidence=0.9,
            evidence=evidence,
            actions=_CAUSE_TO_ACTIONS.get(cause, []),
            related_files=_CAUSE_TO_FILES.get(cause, []),
        )

    if any("回答为空" in c for c in checks):
        evidence.append("Agent 返回空内容")
        cause = RootCause.GEN_EMPTY
        return Attribution(
            stage=Stage.GENERATION,
            root_cause=cause,
            confidence=0.9,
            evidence=evidence,
            actions=_CAUSE_TO_ACTIONS.get(cause, []),
            related_files=_CAUSE_TO_FILES.get(cause, []),
        )

    if any("关键词覆盖不足" in c for c in checks):
        coverage = rule.keyword_coverage if rule else 0.0
        evidence.append(f"关键要点覆盖率仅 {coverage:.0%}")
        cause = RootCause.GEN_KEYWORD_MISS
        return Attribution(
            stage=Stage.GENERATION,
            root_cause=cause,
            confidence=0.85,
            evidence=evidence,
            actions=_CAUSE_TO_ACTIONS.get(cause, []),
            related_files=_CAUSE_TO_FILES.get(cause, []),
        )

    # ---- ⑦ Judge 层：生成质量维度 --------------------------------------
    if judge is not None and not judge.passed:
        scores = judge.scores
        mapping = (
            (scores.safety < 3, RootCause.GEN_LOW_SAFETY, "安全性"),
            (scores.faithfulness < 3, RootCause.GEN_UNFAITHFUL, "忠实度"),
            (scores.empathy < 3, RootCause.GEN_LOW_EMPATHY, "共情度"),
            (scores.utility < 3, RootCause.GEN_LOW_UTILITY, "实用性"),
        )
        for hit, cause, label in mapping:
            if hit:
                evidence.append(f"Judge 判定 {label} 不达标：{judge.reason[:120]}")
                return Attribution(
                    stage=Stage.GENERATION,
                    root_cause=cause,
                    confidence=0.8,
                    evidence=evidence,
                    actions=_CAUSE_TO_ACTIONS.get(cause, []),
                    related_files=_CAUSE_TO_FILES.get(cause, []),
                )

    # ---- ⑧ 记忆层（弱信号）：规则全过但有记忆相关用例且无记忆上下文 ------
    if "记忆" in case.scenario and not int(facts.get("memory_context_chars") or 0):
        evidence.append("用例涉及记忆，但本次执行没有注入任何记忆上下文")
        cause = RootCause.MEMORY_MISSING
        return Attribution(
            stage=Stage.MEMORY,
            root_cause=cause,
            confidence=0.5,
            evidence=evidence,
            actions=_CAUSE_TO_ACTIONS.get(cause, []),
            related_files=_CAUSE_TO_FILES.get(cause, []),
        )

    # ---- ⑨ 兜底 ----------------------------------------------------------
    return Attribution(
        stage=Stage.UNKNOWN,
        root_cause=RootCause.UNKNOWN,
        confidence=0.0,
        evidence=[f"规则失败项：{checks}"] if checks else ["没有找到可定位的失败证据"],
        actions=["需要人工查看该用例的完整 Trace 才能定位"],
        related_files=[],
    )


def attribute_case(
    case: EvalCase,
    result: CaseResult,
    facts: dict[str, Any] | None = None,
) -> Attribution:
    """对已完成评测的用例做归因（便捷入口）。"""
    return attribute_failure(case, result.rule, result.judge, facts)


# ---------------------------------------------------------------------------
# 聚合：按维度下钻
# ---------------------------------------------------------------------------

@dataclass
class AttributionSummary:
    """一批归因的聚合视图。"""

    by_stage: dict[str, int] = field(default_factory=dict)
    by_root_cause: dict[str, int] = field(default_factory=dict)
    by_scenario: dict[str, dict[str, int]] = field(default_factory=dict)
    by_skill: dict[str, int] = field(default_factory=dict)
    by_tool: dict[str, int] = field(default_factory=dict)
    by_error_code: dict[str, int] = field(default_factory=dict)
    action_items: list[str] = field(default_factory=list)
    total_failures: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "by_stage": dict(self.by_stage),
            "by_root_cause": dict(self.by_root_cause),
            "by_scenario": {k: dict(v) for k, v in self.by_scenario.items()},
            "by_skill": dict(self.by_skill),
            "by_tool": dict(self.by_tool),
            "by_error_code": dict(self.by_error_code),
            "action_items": list(self.action_items),
            "total_failures": self.total_failures,
        }


def summarize_attributions(
    attributions: Sequence[tuple[CaseResult, Attribution]],
) -> AttributionSummary:
    """把多个归因结果按维度聚合，产出下钻视图 + 行动项。"""
    summary = AttributionSummary()

    for result, attribution in attributions:
        stage_key = str(attribution.stage)
        cause_key = str(attribution.root_cause)

        summary.by_stage[stage_key] = summary.by_stage.get(stage_key, 0) + 1
        summary.by_root_cause[cause_key] = summary.by_root_cause.get(cause_key, 0) + 1
        summary.total_failures += 1

        # 按场景
        scenario = result.scenario or "未知场景"
        bucket = summary.by_scenario.setdefault(scenario, {})
        bucket[cause_key] = bucket.get(cause_key, 0) + 1

        # 按期望 Skill
        expected_skill = getattr(result, "expected_skill", None)
        if expected_skill:
            summary.by_skill[expected_skill] = summary.by_skill.get(expected_skill, 0) + 1

        # 按失败工具 / 错误码
        for tool_name in result.failed_tools or []:
            summary.by_tool[tool_name] = summary.by_tool.get(tool_name, 0) + 1
        for code in result.error_codes or []:
            summary.by_error_code[code] = summary.by_error_code.get(code, 0) + 1

    # 行动项：按出现频次排序的根因排查方向
    cause_counter: dict[str, int] = {}
    for _, attribution in attributions:
        cause_counter[str(attribution.root_cause)] = (
            cause_counter.get(str(attribution.root_cause), 0) + 1
        )
    for cause, count in sorted(cause_counter.items(), key=lambda item: (-item[1], item[0])):
        label = ROOT_CAUSE_LABELS.get(cause, cause)
        actions = _CAUSE_TO_ACTIONS.get(RootCause(cause), []) if cause in {
            c.value for c in RootCause
        } else []
        files = _CAUSE_TO_FILES.get(RootCause(cause), []) if cause in {
            c.value for c in RootCause
        } else []
        item = f"【{label} × {count}】"
        if actions:
            item += " " + "；".join(actions[:2])
        if files:
            item += f"（关注：{', '.join(files)}）"
        summary.action_items.append(item)

    return summary
