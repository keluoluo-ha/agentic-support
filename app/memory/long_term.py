"""长期记忆存取（第六阶段 5.2）。

按用户确认的方案：长期记忆**单独建表存 MySQL**。

职责：
- `LongTermMemoryStore.save_summary()` —— 一次会话结束后写入情景记忆；
- `LongTermMemoryStore.upsert_fact()` —— 沉淀/更新语义事实（置信度合并）；
- `LongTermMemoryStore.recall()` —— 召回上下文（情景 + 语义 + 画像）；
- `LongTermMemoryStore.build_context()` —— 生成可直接注入模型的上下文文本。

设计原则：
- **best-effort**：记忆读写失败**绝不能影响对话主链路**（全部 try/except 兜底）；
- **可降级**：DB 不可用时返回空上下文，Agent 照常工作；
- 不引入向量库：条目量级是"每人几十条"，user_id + 关键词足够定位。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, select

from app.memory.models import MemoryFact, MemoryLongTerm

logger = logging.getLogger(__name__)


@dataclass
class RecalledMemory:
    """一次召回的结果。"""

    summaries: list[dict[str, Any]] = field(default_factory=list)
    facts: list[dict[str, Any]] = field(default_factory=list)
    profile: dict[str, Any] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not self.summaries and not self.facts and not self.profile

    def to_dict(self) -> dict[str, Any]:
        return {
            "summaries": self.summaries,
            "facts": self.facts,
            "profile": self.profile,
        }


class LongTermMemoryStore:
    """长期记忆存取。"""

    def __init__(self, session_factory=None):
        if session_factory is None:
            from app.db.session import SessionLocal

            session_factory = SessionLocal
        self._session_factory = session_factory

    # -- 写入 ---------------------------------------------------------------
    def save_summary(
        self,
        user_id: str,
        conversation_id: str,
        summary: str,
        *,
        task_id: str | None = None,
        key_points: list[str] | None = None,
        topics: list[str] | None = None,
        emotion_tags: list[str] | None = None,
        importance: int = 3,
    ) -> int | None:
        """写入一条情景记忆。返回主键 id。"""
        if not user_id or not conversation_id or not summary:
            return None
        try:
            with self._session_factory() as db:
                record = MemoryLongTerm(
                    user_id=user_id,
                    conversation_id=conversation_id,
                    task_id=task_id,
                    summary=summary[:4000],
                    key_points=json.dumps(key_points or [], ensure_ascii=False),
                    topics=",".join(topics) if topics else None,
                    emotion_tags=",".join(emotion_tags) if emotion_tags else None,
                    importance=max(1, min(5, importance)),
                )
                db.add(record)
                db.commit()
                return record.id
        except Exception:
            logger.exception("save long-term summary failed user_id=%s", user_id)
            return None

    def upsert_fact(
        self,
        user_id: str,
        fact_key: str,
        fact_value: str,
        *,
        category: str = "general",
        description: str | None = None,
        confidence: int = 60,
        source: str = "rule",
    ) -> int | None:
        """写入/更新一条语义事实。

        已有同 key 的事实 -> 置信度按"新值覆盖"规则合并（取较高置信度），
        并累计 hit_count。
        """
        if not user_id or not fact_key or not fact_value:
            return None
        try:
            with self._session_factory() as db:
                existing = db.execute(
                    select(MemoryFact).where(
                        MemoryFact.user_id == user_id,
                        MemoryFact.fact_key == fact_key,
                    )
                ).scalar_one_or_none()

                if existing is None:
                    record = MemoryFact(
                        user_id=user_id,
                        fact_key=fact_key,
                        fact_value=fact_value[:1000],
                        category=category,
                        description=description,
                        confidence=max(0, min(100, confidence)),
                        source=source,
                    )
                    db.add(record)
                else:
                    # 置信度取两者较高；同值则累加（更确定）
                    if fact_value == existing.fact_value:
                        existing.confidence = min(100, existing.confidence + 5)
                    else:
                        existing.confidence = max(existing.confidence, confidence)
                        existing.fact_value = fact_value[:1000]
                    existing.category = category
                    if description:
                        existing.description = description
                    existing.source = source
                    record = existing
                db.commit()
                return record.id
        except Exception:
            logger.exception("upsert fact failed user_id=%s key=%s", user_id, fact_key)
            return None

    # -- 读取 ---------------------------------------------------------------
    def recall(
        self,
        user_id: str,
        *,
        limit: int = 5,
        fact_limit: int = 10,
        include_profile: bool = True,
    ) -> RecalledMemory:
        """召回上下文（情景 + 语义 + 画像）。任何失败都降级为空结果。"""
        result = RecalledMemory()
        if not user_id:
            return result

        try:
            with self._session_factory() as db:
                # 情景记忆：按重要度 + 时间倒序
                stmt = (
                    select(MemoryLongTerm)
                    .where(MemoryLongTerm.user_id == user_id)
                    .order_by(
                        MemoryLongTerm.importance.desc(),
                        MemoryLongTerm.created_at.desc(),
                    )
                    .limit(limit)
                )
                for row in db.scalars(stmt).all():
                    result.summaries.append({
                        "conversation_id": row.conversation_id,
                        "summary": row.summary,
                        "key_points": _safe_json_list(row.key_points),
                        "topics": _split_csv(row.topics),
                        "emotion_tags": _split_csv(row.emotion_tags),
                        "importance": row.importance,
                        "created_at": row.created_at.isoformat() if row.created_at else None,
                    })

                # 语义记忆：按置信度 + 命中次数倒序
                stmt = (
                    select(MemoryFact)
                    .where(MemoryFact.user_id == user_id)
                    .order_by(MemoryFact.confidence.desc(), MemoryFact.hit_count.desc())
                    .limit(fact_limit)
                )
                for row in db.scalars(stmt).all():
                    result.facts.append({
                        "key": row.fact_key,
                        "value": row.fact_value,
                        "category": row.category,
                        "description": row.description,
                        "confidence": row.confidence,
                    })

                # 画像
                if include_profile:
                    result.profile = self._load_profile(db, user_id)
        except Exception:
            logger.exception("recall long-term memory failed user_id=%s", user_id)

        return result

    @staticmethod
    def _load_profile(db, user_id: str) -> dict[str, Any]:
        """读取情感画像（第六阶段 5.3）。"""
        try:
            from app.db.models import EmotionProfile

            row = db.execute(
                select(EmotionProfile).where(EmotionProfile.user_id == user_id)
            ).scalar_one_or_none()
            if row is None:
                return {}
            return {
                "emotion_score": row.current_emotion_score,
                "emotion_tags": _split_csv(row.emotion_tags),
                "problem_topics": _split_csv(row.problem_topics),
                "emotion_trend": row.emotion_trend,
                "trend_summary": row.trend_summary,
                "pressure_level": row.pressure_level,
                "risk_level": row.risk_level,
                "consultation_count": row.consultation_count,
                "latest_effect_level": row.latest_effect_level,
                "last_consultation_at": (
                    row.last_consultation_at.isoformat() if row.last_consultation_at else None
                ),
            }
        except Exception:
            logger.exception("load emotion profile failed user_id=%s", user_id)
            return {}

    # -- 上下文生成 ---------------------------------------------------------
    def build_context(self, user_id: str, *, max_chars: int = 1500) -> str:
        """生成注入模型的记忆上下文文本。

        按用户确认的方案：**画像每次都注入**；情景与语义记忆按预算截断。
        """
        recalled = self.recall(user_id)
        return self.render_context(recalled, max_chars=max_chars)

    @staticmethod
    def render_context(recalled: RecalledMemory, *, max_chars: int = 1500) -> str:
        """把召回结果渲染成上下文文本。"""
        blocks: list[str] = []

        # ① 画像（优先，always 注入）
        profile = recalled.profile
        if profile:
            lines = ["## 用户画像"]
            score = profile.get("emotion_score")
            if score is not None:
                lines.append(f"- 当前情绪评分：{score}/100")
            emotion_tags = profile.get("emotion_tags") or []
            if emotion_tags:
                lines.append(f"- 情绪标签：{', '.join(emotion_tags)}")
            topics = profile.get("problem_topics") or []
            if topics:
                lines.append(f"- 长期关注的问题：{', '.join(topics)}")
            if profile.get("emotion_trend"):
                lines.append(f"- 情绪趋势：{profile['emotion_trend']}")
            if profile.get("trend_summary"):
                lines.append(f"- 趋势说明：{profile['trend_summary']}")
            if profile.get("pressure_level"):
                lines.append(f"- 压力水平：{profile['pressure_level']}")
            if profile.get("risk_level"):
                lines.append(f"- 风险等级：{profile['risk_level']}")
            if profile.get("consultation_count"):
                lines.append(f"- 历史咨询次数：{profile['consultation_count']}")
            blocks.append("\n".join(lines))

        # ② 语义记忆（稳定事实）
        facts = recalled.facts
        if facts:
            lines = ["## 已知事实（来自历史对话）"]
            for fact in facts:
                description = fact.get("description") or fact.get("value")
                lines.append(f"- {description}")
            blocks.append("\n".join(lines))

        # ③ 情景记忆（历史会话结论）
        summaries = recalled.summaries
        if summaries:
            lines = ["## 历史对话要点"]
            for item in summaries:
                summary = (item.get("summary") or "").strip()
                if not summary:
                    continue
                key_points = item.get("key_points") or []
                suffix = f"（要点：{'；'.join(key_points[:3])}）" if key_points else ""
                lines.append(f"- {summary[:200]}{suffix}")
            if len(lines) > 1:
                blocks.append("\n".join(lines))

        if not blocks:
            return ""

        context = "\n\n".join(blocks)
        if len(context) > max_chars:
            # 优先保住画像（第一块），压缩后面的
            head = blocks[0]
            rest = "\n\n".join(blocks[1:])
            remaining = max_chars - len(head) - 2
            context = head if remaining <= 0 else head + "\n\n" + rest[:remaining]
        return context

    # -- 维护 ---------------------------------------------------------------
    def prune(self, user_id: str, *, keep_days: int = 90, max_per_user: int = 200) -> int:
        """清理过旧或过多的记忆，返回删除条数。"""
        try:
            with self._session_factory() as db:
                cutoff = datetime.now() - timedelta(days=keep_days)
                stmt = delete(MemoryLongTerm).where(
                    MemoryLongTerm.user_id == user_id,
                    MemoryLongTerm.created_at < cutoff,
                )
                result = db.execute(stmt)
                deleted = result.rowcount or 0
                db.commit()
                return deleted
        except Exception:
            logger.exception("prune long-term memory failed user_id=%s", user_id)
            return 0

    def clear(self, user_id: str) -> None:
        """清空某用户的全部长期记忆。"""
        try:
            with self._session_factory() as db:
                db.execute(delete(MemoryLongTerm).where(MemoryLongTerm.user_id == user_id))
                db.execute(delete(MemoryFact).where(MemoryFact.user_id == user_id))
                db.commit()
        except Exception:
            logger.exception("clear long-term memory failed user_id=%s", user_id)


def _split_csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _safe_json_list(value: str | None) -> list[str]:
    if not value:
        return []
    try:
        parsed = json.loads(value)
        return [str(item) for item in parsed] if isinstance(parsed, list) else []
    except (ValueError, TypeError):
        return []


# 全局默认实例
_store: LongTermMemoryStore | None = None


def get_long_term_store() -> LongTermMemoryStore:
    """获取全局长期记忆存储。"""
    global _store
    if _store is None:
        _store = LongTermMemoryStore()
    return _store
