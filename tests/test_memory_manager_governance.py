"""记忆管理器治理集成测试（阶段 3.3）。

验证治理器接进 MemoryManager 后的实际行为：
- 实时业务事实不会写进长期记忆；
- 敏感信息写入前被脱敏；
- 冲突事实按来源优先级裁决；
- 治理可关闭（向后兼容）。
"""
import pytest

from app.memory.governance import GovernanceAction, MemorySource
from app.memory.manager import MemoryManager


class FakeLongTerm:
    """记录写入内容的假长期记忆存储。"""

    def __init__(self, facts=None):
        self.summaries = []
        self.facts = dict(facts or {})
        self.recalled_facts = []

    def save_summary(self, user_id, conversation_id, summary, **kwargs):
        self.summaries.append(summary)
        return len(self.summaries)

    def upsert_fact(self, user_id, key, value, **kwargs):
        self.facts[key] = value
        return len(self.facts)

    def recall(self, user_id, limit=5, fact_limit=10, include_profile=True):
        from app.memory.long_term import RecalledMemory

        result = RecalledMemory()
        result.facts = list(self.recalled_facts)
        result.profile = {}
        return result

    def render_context(self, recalled, max_chars=1500):
        lines = [f"- {f.get('value')}" for f in recalled.facts]
        return "\n".join(lines)


@pytest.fixture()
def manager():
    return MemoryManager(long_term=FakeLongTerm())


class TestPersistGovernance:
    def test_volatile_summary_is_not_written(self, manager):
        results = manager.persist_session(
            "u1", "c1", summary="您的订单SF1234567890还在运输途中。"
        )
        assert manager.long_term.summaries == []
        assert results[0].action == GovernanceAction.REJECT_VOLATILE

    def test_stable_summary_is_written(self, manager):
        manager.persist_session("u1", "c1", summary="用户咨询了退货政策条款。")
        assert len(manager.long_term.summaries) == 1

    def test_sensitive_summary_is_redacted(self, manager):
        manager.persist_session("u1", "c1", summary="用户手机号13812345678，咨询了功能。")
        assert "13812345678" not in manager.long_term.summaries[0]

    def test_volatile_fact_is_not_written(self, manager):
        manager.persist_session("u1", "c1", facts={"order_status": "已发货"})
        assert manager.long_term.facts == {}

    def test_stable_fact_is_written(self, manager):
        manager.persist_session("u1", "c1", facts={"preference": "中文回复"})
        assert manager.long_term.facts == {"preference": "中文回复"}

    def test_sensitive_fact_is_redacted(self, manager):
        manager.persist_session("u1", "c1", facts={"contact": "13812345678"})
        assert manager.long_term.facts["contact"] != "13812345678"

    def test_governance_can_be_disabled(self):
        manager = MemoryManager(long_term=FakeLongTerm(), enable_governance=False)
        manager.persist_session("u1", "c1", summary="订单SF1234567890在途中。")
        assert len(manager.long_term.summaries) == 1

    def test_results_returned(self, manager):
        results = manager.persist_session("u1", "c1", summary="咨询了政策。")
        assert len(results) == 1
        assert results[0].accepted


class TestConflictResolution:
    def test_rule_source_overrides_session(self):
        store = FakeLongTerm()
        store.recalled_facts = [{"key": "occupation", "value": "在校生", "source": "session"}]
        manager = MemoryManager(long_term=store)
        manager.persist_session(
            "u1", "c1",
            facts={"occupation": "已工作"},
            fact_sources={"occupation": MemorySource.RULE},
        )
        assert store.facts["occupation"] == "已工作"

    def test_session_does_not_override_rule(self):
        store = FakeLongTerm()
        store.recalled_facts = [{"key": "occupation", "value": "在校生", "source": "rule"}]
        manager = MemoryManager(long_term=store)
        manager.persist_session(
            "u1", "c1",
            facts={"occupation": "已工作"},
            fact_sources={"occupation": MemorySource.SESSION},
        )
        assert store.facts == {}


class TestReadSideFilter:
    def test_volatile_fact_filtered_on_recall(self):
        """老数据（未经治理）里的实时事实，召回时也不注入模型。"""
        store = FakeLongTerm()
        store.recalled_facts = [
            {"key": "order_status", "value": "已发货", "source": "session"},
            {"key": "preference", "value": "中文回复", "source": "session"},
        ]
        manager = MemoryManager(long_term=store)
        context = manager.build_context("u1")
        assert "已发货" not in context.text
        assert "中文回复" in context.text
        assert context.volatile_skipped
