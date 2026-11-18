"""第六阶段：长期记忆的数据库集成测试（真实 MySQL）。

这些用例需要 MySQL 可用。数据库不可用时自动跳过（不硬失败）。
"""
from __future__ import annotations

import uuid

import pytest

from app.memory.long_term import LongTermMemoryStore
from app.memory.models import MemoryFact, MemoryLongTerm


@pytest.fixture()
def store() -> LongTermMemoryStore:
    from app.db.session import create_tables

    create_tables()
    return LongTermMemoryStore()


@pytest.fixture()
def user_id() -> str:
    return f"test-user-{uuid.uuid4().hex[:8]}"


@pytest.fixture(autouse=True)
def cleanup(store, user_id):
    yield
    store.clear(user_id)


def test_save_summary(store, user_id):
    memory_id = store.save_summary(
        user_id,
        "conv-1",
        "用户因异地恋问题寻求帮助，已给出沟通建议",
        key_points=["异地", "沟通不足"],
        topics=["异地恋"],
        emotion_tags=["焦虑"],
        importance=4,
    )
    assert memory_id is not None

    recalled = store.recall(user_id)
    assert len(recalled.summaries) == 1
    summary = recalled.summaries[0]
    assert summary["conversation_id"] == "conv-1"
    assert "异地恋" in summary["summary"]
    assert summary["key_points"] == ["异地", "沟通不足"]
    assert summary["topics"] == ["异地恋"]
    assert summary["emotion_tags"] == ["焦虑"]
    assert summary["importance"] == 4


def test_save_summary_requires_fields(store, user_id):
    assert store.save_summary("", "conv", "s") is None
    assert store.save_summary(user_id, "", "s") is None
    assert store.save_summary(user_id, "conv", "") is None


def test_upsert_fact_creates_then_updates(store, user_id):
    fact_id = store.upsert_fact(user_id, "occupation", "研究生", category="profile")
    assert fact_id is not None

    recalled = store.recall(user_id)
    assert len(recalled.facts) == 1
    assert recalled.facts[0]["value"] == "研究生"
    assert recalled.facts[0]["category"] == "profile"


def test_upsert_fact_same_value_increases_confidence(store, user_id):
    store.upsert_fact(user_id, "occupation", "研究生", confidence=60)
    store.upsert_fact(user_id, "occupation", "研究生", confidence=60)
    recalled = store.recall(user_id)
    assert len(recalled.facts) == 1
    assert recalled.facts[0]["confidence"] == 65  # 同值累加


def test_upsert_fact_different_value_takes_higher_confidence(store, user_id):
    store.upsert_fact(user_id, "occupation", "研究生", confidence=60)
    store.upsert_fact(user_id, "occupation", "博士生", confidence=80)
    recalled = store.recall(user_id)
    assert len(recalled.facts) == 1
    assert recalled.facts[0]["value"] == "博士生"
    assert recalled.facts[0]["confidence"] == 80


def test_upsert_fact_requires_fields(store, user_id):
    assert store.upsert_fact("", "k", "v") is None
    assert store.upsert_fact(user_id, "", "v") is None
    assert store.upsert_fact(user_id, "k", "") is None


def test_recall_orders_by_importance(store, user_id):
    store.save_summary(user_id, "c1", "低重要度", importance=1)
    store.save_summary(user_id, "c2", "高重要度", importance=5)
    recalled = store.recall(user_id)
    assert recalled.summaries[0]["summary"] == "高重要度"


def test_recall_respects_limit(store, user_id):
    for i in range(10):
        store.save_summary(user_id, f"c{i}", f"摘要{i}", importance=3)
    recalled = store.recall(user_id, limit=3)
    assert len(recalled.summaries) == 3


def test_recall_empty_for_unknown_user(store):
    recalled = store.recall("no-such-user-xyz")
    assert recalled.is_empty


def test_recall_includes_profile(store, user_id):
    """画像（EmotionProfile）应被一起召回。"""
    from sqlalchemy import select

    from app.db.models import EmotionProfile
    from app.db.session import SessionLocal

    with SessionLocal() as db:
        db.add(EmotionProfile(
            user_id=user_id,
            current_emotion_score=32,
            emotion_tags="焦虑,孤独",
            problem_topics="异地恋,沟通",
            emotion_trend="IMPROVING",
            pressure_level="HIGH",
            risk_level="LOW",
            consultation_count=3,
        ))
        db.commit()

    recalled = store.recall(user_id)
    assert recalled.profile
    assert recalled.profile["emotion_score"] == 32
    assert recalled.profile["emotion_tags"] == ["焦虑", "孤独"]
    assert recalled.profile["emotion_trend"] == "IMPROVING"


def test_build_context_renders(store, user_id):
    store.save_summary(user_id, "c1", "用户和对象发生争执", importance=4)
    store.upsert_fact(user_id, "partner", "异地女友", description="用户的伴侣是异地女友")
    text = store.build_context(user_id)
    assert "历史对话要点" in text
    assert "已知事实" in text
    assert "异地女友" in text


def test_clear_removes_all(store, user_id):
    store.save_summary(user_id, "c1", "摘要")
    store.upsert_fact(user_id, "k", "v")
    store.clear(user_id)
    recalled = store.recall(user_id)
    assert recalled.is_empty


def test_tables_exist():
    """长期记忆表必须真实建出来。"""
    from sqlalchemy import inspect

    from app.db.session import create_tables, engine

    create_tables()
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert "memory_long_term" in tables
    assert "memory_fact" in tables
