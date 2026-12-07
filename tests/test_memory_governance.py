"""长期记忆治理测试（阶段 3.3）。

覆盖三件事：
1. 脱敏 —— 敏感信息不进长期记忆；
2. 实时业务事实黑名单 —— 会变的状态不进长期记忆；
3. 冲突检测 + 来源优先级裁决 —— 冲突事实不被静默覆盖。
"""
import pytest

from app.memory.governance import (
    GovernanceAction,
    MemoryGovernance,
    MemorySource,
    detect_conflict,
    is_volatile_fact,
    redact,
    source_priority,
)


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------
class TestRedact:
    def test_redacts_phone(self):
        assert "13812345678" not in redact("手机号13812345678")
        assert "已脱敏" in redact("手机号13812345678")

    def test_redacts_id_card(self):
        assert "110101199001011234" not in redact("身份证110101199001011234")

    def test_redacts_email(self):
        assert "a.b@c.com" not in redact("邮箱a.b@c.com")

    def test_redacts_address(self):
        out = redact("地址北京市朝阳区建国路88号")
        assert "建国路88号" not in out

    def test_redacts_tracking_number(self):
        assert "SF1234567890" not in redact("运单SF1234567890")

    def test_keeps_normal_text(self):
        text = "用户是企业版套餐用户，偏好中文回复"
        assert redact(text) == text

    def test_handles_none(self):
        assert redact(None) == ""


# ---------------------------------------------------------------------------
# 实时业务事实黑名单
# ---------------------------------------------------------------------------
class TestVolatileFacts:
    @pytest.mark.parametrize("text", [
        "订单SF1234567890还没发货",
        "订单12345678处于退款中",
        "我的包裹已签收",
        "库存不足，暂时无货",
        "余额是 128.50 元",
        "退款 99 元已到账",
        "3天内到账",
        "订单号：ABC1234567",
    ])
    def test_detects_volatile(self, text):
        volatile, category = is_volatile_fact(text)
        assert volatile, f"应识别为实时业务事实：{text}"
        assert category

    @pytest.mark.parametrize("text", [
        "用户是企业版套餐用户",
        "用户偏好中文回复",
        "用户所在行业是制造业",
        "用户习惯在晚上咨询",
        "用户购买的是年度订阅",
    ])
    def test_stable_facts_pass(self, text):
        volatile, _ = is_volatile_fact(text)
        assert not volatile, f"不应识别为实时业务事实：{text}"

    def test_empty_text(self):
        assert is_volatile_fact("") == (False, None)
        assert is_volatile_fact(None) == (False, None)


# ---------------------------------------------------------------------------
# 冲突检测
# ---------------------------------------------------------------------------
class TestConflictDetection:
    def test_same_value_no_conflict(self):
        assert detect_conflict("k", "v", "v") == (False, None)

    def test_empty_no_conflict(self):
        assert detect_conflict("k", "", "v") == (False, None)

    def test_mutually_exclusive_detected(self):
        conflict, detail = detect_conflict("occupation", "已工作", "在校生")
        assert conflict
        assert "互斥" in detail

    def test_different_value_same_key_is_conflict(self):
        conflict, _ = detect_conflict("preference", "中文", "英文")
        assert conflict


# ---------------------------------------------------------------------------
# 来源优先级
# ---------------------------------------------------------------------------
class TestSourcePriority:
    def test_rule_highest(self):
        assert source_priority(MemorySource.RULE) > source_priority(MemorySource.SESSION)

    def test_global_lowest(self):
        assert source_priority(MemorySource.GLOBAL) < source_priority(MemorySource.CUSTOMER)

    def test_unknown_source_defaults_to_session(self):
        assert source_priority("something_odd") == source_priority(MemorySource.SESSION)


# ---------------------------------------------------------------------------
# 治理器
# ---------------------------------------------------------------------------
class TestGovernance:
    def setup_method(self):
        self.gov = MemoryGovernance()

    # -- 情景记忆 -----------------------------------------------------------
    def test_summary_accepted(self):
        result = self.gov.govern_summary("用户询问了退货政策，我们告知了具体条款。")
        assert result.action == GovernanceAction.ACCEPT
        assert result.accepted

    def test_summary_rejects_volatile(self):
        result = self.gov.govern_summary("用户的订单SF1234567890还在运输中。")
        assert result.action == GovernanceAction.REJECT_VOLATILE
        assert not result.accepted
        assert result.volatile_category

    def test_summary_redacts(self):
        result = self.gov.govern_summary("用户手机号13812345678，询问了产品功能。")
        assert result.action == GovernanceAction.REDACTED
        assert "13812345678" not in result.content

    def test_summary_rejects_empty(self):
        result = self.gov.govern_summary("")
        assert result.action == GovernanceAction.REJECT_EMPTY
        assert not result.accepted

    # -- 语义事实 -----------------------------------------------------------
    def test_fact_accepted(self):
        result = self.gov.govern_fact("preference", "中文回复")
        assert result.action == GovernanceAction.ACCEPT
        assert result.accepted

    def test_fact_rejects_volatile(self):
        result = self.gov.govern_fact("order_status", "已发货")
        assert result.action == GovernanceAction.REJECT_VOLATILE
        assert not result.accepted

    def test_fact_higher_priority_source_wins(self):
        result = self.gov.govern_fact(
            "occupation", "已工作",
            source=MemorySource.RULE,
            existing={"value": "在校生", "source": MemorySource.SESSION},
        )
        assert result.action == GovernanceAction.MERGED
        assert result.accepted
        assert "优先级" in result.reason

    def test_fact_lower_priority_source_rejected(self):
        result = self.gov.govern_fact(
            "occupation", "已工作",
            source=MemorySource.SESSION,
            existing={"value": "在校生", "source": MemorySource.RULE},
        )
        assert result.action == GovernanceAction.REJECT_LOWER_PRIORITY
        assert not result.accepted

    def test_fact_same_priority_keeps_existing(self):
        result = self.gov.govern_fact(
            "occupation", "已工作",
            source=MemorySource.SESSION,
            existing={"value": "在校生", "source": MemorySource.SESSION},
        )
        assert result.action == GovernanceAction.REJECT_LOWER_PRIORITY

    def test_fact_redacts(self):
        result = self.gov.govern_fact("contact", "13812345678")
        assert result.action == GovernanceAction.REDACTED
        assert "13812345678" not in result.content

    def test_fact_rejects_empty_key(self):
        result = self.gov.govern_fact("", "value")
        assert result.action == GovernanceAction.REJECT_EMPTY

    def test_fact_rejects_empty_value(self):
        result = self.gov.govern_fact("key", "")
        assert result.action == GovernanceAction.REJECT_EMPTY

    def test_fact_without_existing_is_accepted(self):
        result = self.gov.govern_fact("k", "v", existing=None)
        assert result.accepted
