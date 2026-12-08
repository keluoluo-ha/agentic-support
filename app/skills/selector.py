"""Skill 选择器：规则优先 + LLM 择优 + 自动降级。

任务书第六阶段 6.2 要求：
"基于用户输入的意图匹配，选择最合适的 Skill 加载。加载的 Skill 应能指导后续的 ReAct 执行。"

本项目的现实约束（DashScope 账期不稳定 + 成本控制）决定了**双通道**设计：

    ① 规则通道（主通道）
       纯关键词/正则匹配，**零 LLM 调用**，确定性强、可测试、可解释。
       命中即选定，直接进入执行。

    ② LLM 通道（增强通道）
       规则未命中（或置信度不足）时，用 LLM 从候选 Skill 中择优。
       优势：能理解"我现在心情很差"这类无关键词的隐含意图。

    ③ 降级
       LLM 不可用（欠费/超时/异常）时，落到规则通道的次优匹配，
       或 default_skill。**任何情况下都能返回一个可用 Skill，绝不空手而归。**

关键设计：LLM 通道的失败**必须静默降级**，不能影响主链路。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from app.skills.metadata import SkillMetadata, metadata_to_prompt
from app.skills.registry import SkillRegistry, get_registry
from app.schema import Message

logger = logging.getLogger(__name__)

# 规则通道：分数 >= 该值认为命中（置信度足够）
RULE_CONFIDENCE_THRESHOLD = 2
# 规则通道：低于该值但 >0 时，视为"弱命中"，仍会使用但不触发 LLM
WEAK_MATCH_THRESHOLD = 1
# 归一化后的置信度阈值（confidence 范围 0~1）
CONFIDENCE_THRESHOLD = 0.4


@dataclass
class SkillSelection:
    """一次 Skill 选择的结果。"""

    skill_name: str
    confidence: float = 0.0
    channel: str = "rule"          # rule | llm | fallback | default | reconciled
    reason: str = ""
    matched_keywords: list[str] = field(default_factory=list)
    candidates: list[str] = field(default_factory=list)
    llm_error: str | None = None
    # 阶段 3.2：reconcile 结果 —— 规则与模型不一致时的处置说明
    reconcile_note: str | None = None
    # 阶段 3.2：规则通道独立命中的领域（跨域判定用）
    rule_domains: list[str] = field(default_factory=list)
    # 阶段 3.2：是否识别为跨域问题（需要 Multi 模式）
    is_cross_domain: bool = False
    # 阶段 3.2：跨域时建议切换的模式
    suggested_mode: str | None = None

    @property
    def is_confident(self) -> bool:
        """置信度是否足够（confidence 已归一化到 0~1）。"""
        return self.confidence >= CONFIDENCE_THRESHOLD

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_name": self.skill_name,
            "confidence": self.confidence,
            "channel": self.channel,
            "reason": self.reason,
            "matched_keywords": self.matched_keywords,
            "candidates": self.candidates,
            "llm_error": self.llm_error,
            "reconcile_note": self.reconcile_note,
            "rule_domains": list(self.rule_domains),
            "is_cross_domain": self.is_cross_domain,
            "suggested_mode": self.suggested_mode,
        }


class SkillSelector:
    """Skill 选择器。"""

    def __init__(
        self,
        registry: SkillRegistry | None = None,
        *,
        default_skill: str | None = None,
        llm=None,
        use_llm: bool = True,
        owner=None,
    ) -> None:
        self.registry = registry or get_registry()
        self.default_skill = default_skill
        # llm 需要提供 ask_tool(messages, system_msgs=None, tools=None) -> 有 .content 的对象
        self.llm = llm
        self.use_llm = use_llm
        # owner（通常是 Agent）—— 用于动态取 Agent 当前的 llm
        self.owner = owner

    # -- 规则通道 -----------------------------------------------------------
    def rule_scores(self, text: str) -> list[tuple[SkillMetadata, int, list[str]]]:
        """对所有 Skill 打分并排序（分数降序，同分按 priority 降序）。"""
        scored: list[tuple[SkillMetadata, int, list[str]]] = []
        for skill in self.registry.all():
            score, hits = skill.match_score(text)
            if score > 0:
                scored.append((skill, score, hits))
        scored.sort(key=lambda item: (item[1], item[0].priority), reverse=True)
        return scored

    # -- 主入口 -------------------------------------------------------------
    def select(
        self,
        user_input: str,
        *,
        context: str = "",
        use_llm: bool | None = None,
    ) -> SkillSelection:
        """根据用户输入选择 Skill。

        参数
            user_input: 用户本轮输入
            context: 额外上下文（可为空），会一起参与匹配
            use_llm: 是否允许走 LLM 通道（默认跟随构造参数）

        阶段 3.2：规则与模型的结果会做 **reconcile**——
        规则强命中时不被低置信度的模型结果推翻；模型结果置信度不足时以规则兜底。
        同时识别**跨域问题**（同时涉及订单与商品等），给出切换 Multi 模式的建议。
        """
        text = f"{context}\n{user_input}".strip() if context else user_input

        # 统一解析 LLM 通道开关。
        #
        # 修复：原先这里写成 `(use_llm is None or use_llm)`，
        # 语义是"use_llm 为 None 时一律走 LLM 通道" —— 导致构造参数
        # `self.use_llm = False` 被**静默忽略**，调用方无法关闭 LLM 通道。
        # 正确语义是"None 表示跟随构造参数"。
        if use_llm is None:
            use_llm = self.use_llm

        # ① 规则通道
        scored = self.rule_scores(text)
        rule_domains = self._detect_domains(scored)

        if scored:
            best_skill, best_score, best_hits = scored[0]
            if best_score >= RULE_CONFIDENCE_THRESHOLD:
                selection = SkillSelection(
                    skill_name=best_skill.name,
                    confidence=min(1.0, best_score / 6.0),
                    channel="rule",
                    reason=f"规则命中：{', '.join(best_hits[:5])}",
                    matched_keywords=best_hits,
                    candidates=[s.name for s, _, _ in scored],
                )
                return self._finalize(selection, rule_domains)

            # 弱命中：先用弱命中兜底，若允许 LLM 则尝试让 LLM 择优
            if use_llm and self._resolve_llm() is not None:
                candidates = [s.name for s, _, _ in scored[:3]]
                llm_result = self._select_by_llm(user_input, candidates)
                if llm_result is not None:
                    llm_result.matched_keywords = best_hits
                    llm_result.candidates = [s.name for s, _, _ in scored]
                    # 阶段 3.2：reconcile —— 规则与模型不一致时怎么裁决
                    llm_result = self._reconcile(llm_result, best_skill, best_score)
                    return self._finalize(llm_result, rule_domains)
            selection = SkillSelection(
                skill_name=best_skill.name,
                confidence=best_score / 6.0,
                channel="rule",
                reason=f"弱规则命中：{', '.join(best_hits[:5])}",
                matched_keywords=best_hits,
                candidates=[s.name for s, _, _ in scored],
            )
            return self._finalize(selection, rule_domains)

        # ② 规则未命中：交给模型从全部 Skill 里择优
        if use_llm and self._resolve_llm() is not None:
            candidates = [s.name for s in self.registry.all()]
            llm_result = self._select_by_llm(user_input, candidates)
            if llm_result is not None:
                llm_result.candidates = candidates
                return self._finalize(llm_result, rule_domains)

        # ③ 降级
        return self._finalize(self._fallback(), rule_domains)

    # -- reconcile（阶段 3.2）------------------------------------------------
    def _reconcile(
        self,
        llm_selection: SkillSelection,
        rule_skill: SkillMetadata,
        rule_score: int,
    ) -> SkillSelection:
        """规则与模型结果的裁决。

        规则（关键词匹配）是**确定性**的，模型是**概率性**的。两者冲突时：

        ┌─────────────────────────┬──────────────────────────────┐
        │ 场景                     │ 裁决                          │
        ├─────────────────────────┼──────────────────────────────┤
        │ 规则强命中 + 模型不同     │ **保留规则**（模型置信度不够） │
        │ 规则强命中 + 模型相同     │ 采纳模型（标记 reconciled）    │
        │ 规则弱命中 + 模型选了别的  │ **采纳模型**（模型更灵活）     │
        │ 模型置信度低 + 规则有命中  │ **回退规则**                  │
        └─────────────────────────┴──────────────────────────────┘

        为什么"规则强命中不被低置信度模型推翻"：
        关键词命中是**可复现**的事实（"我要退款"必然命中 refund 关键词），
        而模型在长对话里容易跑偏 —— 让概率覆盖确定性会让行为不可预测，
        也会让"同一个问题两次路由到不同 Skill"这种事发生。
        """
        rule_confident = rule_score >= RULE_CONFIDENCE_THRESHOLD
        llm_confident = llm_selection.confidence >= CONFIDENCE_THRESHOLD

        if llm_selection.skill_name == rule_skill.name:
            llm_selection.channel = "reconciled"
            llm_selection.reconcile_note = (
                f"规则与模型一致（{rule_skill.name}），置信度 {llm_selection.confidence:.2f}"
            )
            return llm_selection

        # 规则强命中，模型选了别的
        if rule_confident and not llm_confident:
            llm_selection.skill_name = rule_skill.name
            llm_selection.channel = "reconciled"
            llm_selection.confidence = min(1.0, rule_score / 6.0)
            llm_selection.reconcile_note = (
                f"规则强命中（{rule_skill.name}，分数 {rule_score}），"
                f"模型置信度 {llm_selection.confidence:.2f} 不足以推翻，保留规则结果"
            )
            return llm_selection

        # 规则弱命中，模型选了别的 —— 采纳模型（更灵活）
        if not rule_confident and llm_confident:
            llm_selection.reconcile_note = (
                f"规则弱命中（{rule_skill.name}，分数 {rule_score}），采纳模型结果"
            )
            return llm_selection

        # 两边都不够自信 —— 回退规则
        llm_selection.skill_name = rule_skill.name
        llm_selection.channel = "reconciled"
        llm_selection.confidence = max(llm_selection.confidence, rule_score / 6.0)
        llm_selection.reconcile_note = (
            f"模型置信度 {llm_selection.confidence:.2f} 与规则分数 {rule_score} 均不足，"
            f"回退到规则结果（{rule_skill.name}）"
        )
        return llm_selection

    # -- 跨域识别（阶段 3.2）------------------------------------------------
    def detect_domains(self, text: str) -> list[str]:
        """独立命中了哪些业务域（公开入口）。

        阶段 6 的 Runner 用它在**执行前**判断"是不是跨域问题"，
        以便自动切换到 Multi 模式 —— 这个判断必须发生在
        Agent 跑起来之前，所以不能依赖 Agent 执行后的 `execution.is_cross_domain`。

        只走规则通道（零 LLM 调用）—— 路由判断不该有额外的模型开销与延迟。
        """
        scored = self.rule_scores(text)
        return self._detect_domains(scored)

    def _detect_domains(
        self,
        scored: list[tuple[SkillMetadata, int, list[str]]],
    ) -> list[str]:
        """从规则打分结果里识别命中了哪些业务域。

        只统计**独立强命中**的域（分数 >= 阈值）——
        一个关键词偶然命中不算跨域。
        """
        domains: list[str] = []
        for skill, score, _hits in scored:
            if score < RULE_CONFIDENCE_THRESHOLD:
                continue
            domain = getattr(skill, "domain", "general") or "general"
            # 通用兜底域不参与跨域判定（它跟什么都"沾边"）
            if domain == "general":
                continue
            if domain not in domains:
                domains.append(domain)
        return domains

    def _finalize(self, selection: SkillSelection, rule_domains: list[str]) -> SkillSelection:
        """收尾：补上跨域标记与建议模式。"""
        selection.rule_domains = list(rule_domains)
        if len(rule_domains) >= 2:
            selection.is_cross_domain = True
            selection.suggested_mode = "multi"
        return selection

    # -- LLM 通道 -----------------------------------------------------------
    def _resolve_llm(self):
        """取得用于择优的 LLM。

        优先用构造时传入的 llm；没有则向 owner（Agent）要。
        **每次调用都重新解析** —— 因为 Agent 的 llm 可能在构造之后被替换
        （测试里换 FakeLLM、或运行时切换模型），缓存旧引用会导致
        "以为在用 Mock，实际在调真实付费接口"。
        """
        if self.llm is not None:
            return self.llm
        owner = getattr(self, "owner", None)
        if owner is not None:
            return getattr(owner, "llm", None)
        return None

    def _select_by_llm(self, user_input: str, candidates: list[str]) -> SkillSelection | None:
        """让 LLM 从候选 Skill 中选一个。失败返回 None（调用方降级）。"""
        llm = self._resolve_llm()
        if llm is None or not candidates:
            return None
        skill_list = [self.registry.get(name) for name in candidates]
        skills = [s for s in skill_list if s is not None]
        if not skills:
            return None

        option_lines = "\n".join(metadata_to_prompt(s) for s in skills)
        prompt = (
            "你是 Skill 路由器。根据用户当前诉求，从下面的 Skill 中选择最匹配的一个。\n"
            "只输出 Skill 名称，不要输出任何解释。\n\n"
            f"可选 Skill：\n{option_lines}\n\n"
            f"用户输入：{user_input}\n\n"
            "最匹配的 Skill 名称是："
        )

        try:
            resp = llm.ask_tool(
                messages=[Message.user_message(prompt)],
            )
            content = (getattr(resp, "content", "") or "").strip()
            if not content and isinstance(resp, dict):
                content = str(resp.get("content", "")).strip()
            if not content:
                logger.warning("skill llm selection returned empty content")
                return None
            chosen = self._extract_name(content, skills)
            if chosen is None:
                logger.warning("skill llm selection unparsable content=%r", content[:120])
                return None
            return SkillSelection(
                skill_name=chosen,
                confidence=0.8,
                channel="llm",
                reason=f"LLM 择优：{content[:60]}",
            )
        except Exception as exc:
            # 关键：LLM 不可用（欠费/超时/网络）必须静默降级，不能影响主链路
            logger.warning("skill llm selection failed, falling back: %s", exc)
            return SkillSelection(
                skill_name=self._fallback_name(),
                confidence=0.3,
                channel="fallback",
                reason=f"LLM 通道失败，降级到规则兜底：{exc}",
                llm_error=str(exc),
            )

    @staticmethod
    def _extract_name(content: str, skills: list[SkillMetadata]) -> str | None:
        """从 LLM 输出里解析出 Skill 名（容忍多余空白/标点/解释文字）。"""
        text = content.strip().strip("`").strip()
        # 去掉可能的解释前缀（取第一行）
        first_line = text.splitlines()[0].strip() if text else ""
        for candidate in (text, first_line):
            if not candidate:
                continue
            for skill in skills:
                if skill.name == candidate:
                    return skill.name
            # 退一步：包含匹配
            for skill in skills:
                if skill.name and skill.name in candidate:
                    return skill.name
        # 最后尝试反斜杠去掉标点
        cleaned = re.sub(r"[^\w一-鿿\-_]", "", first_line)
        for skill in skills:
            if cleaned and (cleaned == skill.name or skill.name in cleaned):
                return skill.name
        return None

    # -- 降级 ---------------------------------------------------------------
    def _fallback_name(self) -> str:
        """兜底 Skill 名。

        阶段 3.2：**优先选通用兜底 Skill**（domain=general）。
        否则"你好"这种不含领域关键词的问题会被路由到 priority 最高的
        领域 Skill（订单售后）—— 明明只是打招呼，却加载了一整套售后规范，
        既浪费上下文又容易让模型误以为用户要办售后。
        """
        if self.default_skill and self.registry.has(self.default_skill):
            return self.default_skill
        all_skills = self.registry.all()
        if not all_skills:
            return ""
        # ① 通用兜底域优先
        general = [s for s in all_skills if (getattr(s, "domain", "") or "") == "general"]
        if general:
            return sorted(general, key=lambda s: s.priority, reverse=True)[0].name
        # ② 没有通用域 -> 取 priority 最高的
        return sorted(all_skills, key=lambda s: s.priority, reverse=True)[0].name

    def _fallback(self) -> SkillSelection:
        name = self._fallback_name()
        return SkillSelection(
            skill_name=name,
            confidence=0.1,
            channel="default",
            reason="无规则命中且 LLM 通道不可用，使用默认 Skill",
        )
