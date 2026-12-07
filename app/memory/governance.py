"""长期记忆治理（阶段 3.3）。

问题
----
改造前，写入长期记忆是"直接写"：

    memory_manager.persist_session(user_id, conversation_id, summary=...)
    memory_manager.upsert_fact(user_id, key, value)

三个问题：

1. **敏感信息会进库** —— 对话里出现的手机号、地址、身份证会原样写进长期记忆。
   长期记忆是**跨会话**的，泄露面比单次对话大得多。
2. **实时业务事实被当成稳定事实** —— 用户说"我的订单 A123 还没发货"，
   系统把"订单 A123 未发货"记成长期事实。下一轮订单早发货了，
   模型却还在用那个过期的事实回答用户。**这是客服系统里最隐蔽的错误来源** ——
   它不报错，只是让模型一本正经地说错话。
3. **冲突事实无法裁决** —— 用户上个月说"我是学生"，这个月说"我已毕业"。
   两条都躺在库里，召回时一起塞给模型，模型自己挑一个 —— 结果不可复现。

治理流程
--------
    脱敏 → 业务事实黑名单过滤 → 冲突检测 → 按来源优先级合并 → 写入

来源优先级（高 → 低）：

    rule(规则) > session(会话) > customer(客户档案) > global(全局)

规则最高：它来自系统的确定性判断，最可信。
全局最低：只是"公开常识"，不应该覆盖用户的具体信息。

设计约束
--------
- **best-effort**：治理失败不能影响对话主链路（降级为"不写"）；
- **可解释**：每次拒绝/裁决都给出原因，记入 Trace；
- **不丢原有能力**：治理是**加一层**，不改 `LongTermMemoryStore` 的接口。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 来源优先级
# ---------------------------------------------------------------------------
class MemorySource(StrEnum):
    """记忆来源（数字越大优先级越高）。"""

    GLOBAL = "global"        # 全局常识
    CUSTOMER = "customer"    # 客户档案（CRM）
    SESSION = "session"      # 本次会话中提取
    RULE = "rule"            # 规则推断（系统确定性判断）


# 优先级数值表（高优先级覆盖低优先级）
SOURCE_PRIORITY: dict[str, int] = {
    MemorySource.GLOBAL: 10,
    MemorySource.CUSTOMER: 20,
    MemorySource.SESSION: 30,
    MemorySource.RULE: 40,
}


def source_priority(source: str | None) -> int:
    """来源优先级数值（未知来源按 SESSION 处理）。"""
    return SOURCE_PRIORITY.get(str(source or ""), SOURCE_PRIORITY[MemorySource.SESSION])


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------
# 手机号
_RE_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
# 身份证
_RE_ID_CARD = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
# 银行卡（16-19 位）
_RE_BANK_CARD = re.compile(r"(?<!\d)\d{16,19}(?!\d)")
# 邮箱
_RE_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# 详细地址（省市区 + 详细门牌）
_RE_ADDRESS = re.compile(
    r"[\u4e00-\u9fff]{2,8}(?:省|自治区)?[\u4e00-\u9fff]{2,8}(?:市|自治州|地区)"
    r"[\u4e00-\u9fff]{2,8}(?:区|县|市)[\u4e00-\u9fff0-9A-Za-z\-]{2,30}(?:号|室|栋|幢|单元)"
)
# 运单号 / 订单号（长串数字字母）
# 注意：不用 \b —— 中文字符在 Python re 里也算 word 字符，
# "运单SF123..." 的 单|S 之间没有词边界，\b 会导致漏匹配。
_RE_TRACKING = re.compile(r"(?:SF|SN|YT|ZTO|JD|TD|EMS)[0-9]{8,}", re.IGNORECASE)

# 脱敏规则表：(正则, 替换文本)
_REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    (_RE_ID_CARD, "[身份证已脱敏]"),
    (_RE_BANK_CARD, "[卡号已脱敏]"),
    (_RE_PHONE, "[手机号已脱敏]"),
    (_RE_EMAIL, "[邮箱已脱敏]"),
    (_RE_ADDRESS, "[地址已脱敏]"),
    (_RE_TRACKING, "[单号已脱敏]"),
]


def redact(text: str | None) -> str:
    """对文本脱敏。

    只处理**明确敏感**的模式，不做"猜测式"脱敏 ——
    过度脱敏会把正常内容也毁掉（比如把产品型号 "iPhone 15" 当成别的）。
    """
    if not text:
        return ""
    result = text
    for pattern, replacement in _REDACTIONS:
        result = pattern.sub(replacement, result)
    return result


# ---------------------------------------------------------------------------
# 业务事实黑名单
# ---------------------------------------------------------------------------
# 实时业务事实：会随时间变化，**不该**进长期记忆。
#
# 判据："这个值明天还成立吗？" 不成立的，就不该记。
#
# 每条规则：(正则, 类别名)
_VOLATILE_FACT_RULES: list[tuple[re.Pattern[str], str]] = [
    # 订单状态
    (re.compile(r"(订单|单号|运单|快递|物流|包裹|商品)[^\s，。；]{0,20}(待发货|已发货|已签收|运输中|"
                r"已揽收|派送中|已退回|已取消|退款中|已退款|待收货|已完成|签收)"), "订单状态"),
    # 库存 / 现货
    (re.compile(r"(库存|现货|有货|无货|卖完|售罄|补货中|缺货)"), "库存"),
    # 余额 / 欠费
    # 容忍中间插入的连接词（"余额是 128.50 元"、"余额：128.50"、"还欠费 50 元"）
    (re.compile(r"(余额|欠费|待缴|应付|实付|已扣|扣了|充值)\s*(是|为|：|:)?\s*"
                r"[0-9０-９.,，]+\s*(元|块|人民币|RMB|CNY)?"), "余额/账单"),
    # 金额（具体的钱数）—— 数字+单位，与退款/支付等动词**同句**出现即视为实时金额
    (re.compile(r"(退款|退货|退钱|到账|支付|付款|扣款|扣费|收费|花费)\s*"
                r"[0-9０-９.,，]*\s*[0-9０-９]\s*(元|块钱|块|人民币|RMB|CNY)"), "金额"),
    (re.compile(r"[0-9０-９][0-9０-９.,，]*\s*(元|块钱|人民币|RMB|CNY)\s*"
                r"(退款|退货|到账|支付|付款|扣)"), "金额"),
    # 时间承诺
    (re.compile(r"(今天|明天|后天|本周|下周|本月|下月|[0-9]+\s*天内|[0-9]+\s*小时)"
                r"(内|之内)?\s*(到账|送达|发货|退款|处理|回复|签收)"), "时效承诺"),
    # 具体的物流/订单编号
    (re.compile(r"(?:SF|SN|YT|ZTO|JD|TD|EMS)[0-9]{8,}", re.IGNORECASE), "运单号"),
    (re.compile(r"(订单号?|单号)\s*[:：]?\s*[A-Za-z0-9]{6,}"), "订单号"),
    # 裸状态词（不带主语）—— 事实值可能只有 "已发货" 三个字
    # 前缀用 (?:^|\s|[:：]) 而不是 ^：治理器会把 key 和 value 拼成
    # "order_status 已发货" 一起检测，^ 会漏掉。
    (re.compile(r"(?:^|[\s:：])(已发货|待发货|已签收|运输中|已揽收|派送中|已退回|已取消|"
                r"退款中|已退款|待收货|已完成|缺货|售罄|有货|无货)"), "订单状态"),
]


def is_volatile_fact(text: str | None) -> tuple[bool, str | None]:
    """判断一段文本是否是"实时业务事实"。

    返回 ``(是否命中, 命中的类别)``。

    这类内容**禁止**写入长期记忆 —— 只存稳定偏好。
    """
    if not text:
        return False, None
    for pattern, category in _VOLATILE_FACT_RULES:
        if pattern.search(text):
            return True, category
    return False, None


# ---------------------------------------------------------------------------
# 冲突检测
# ---------------------------------------------------------------------------
# 语义事实的"互斥值" —— 同一个 key 下，这两个值不能同时成立。
_CONFLICT_PAIRS: list[tuple[str, str]] = [
    ("student", "employed"),
    ("在校生", "已工作"),
    ("未绑定", "已绑定"),
    ("未实名", "已实名"),
    ("未开通", "已开通"),
    ("未订阅", "已订阅"),
    ("未启用", "已启用"),
    ("disabled", "enabled"),
    ("inactive", "active"),
    ("not_verified", "verified"),
    ("none", "active"),
]


def detect_conflict(
    key: str,
    new_value: str,
    existing_value: str,
) -> tuple[bool, str | None]:
    """检测两条事实是否冲突。

    返回 ``(是否冲突, 冲突说明)``。

    判定方式：
    1. **完全互斥词对** —— 「在校生」vs「已工作」这类显式互斥；
    2. **同 key 不同值且都非空** —— 无法自动裁决的，交给来源优先级。

    注意：第 2 条是"疑似冲突"而不是"真冲突" —— 用户说"我喜欢 A"和
    "我喜欢 B"可能都是真的（只是场景不同）。所以这类只能靠优先级裁决，
    不能直接丢弃旧值。
    """
    if not new_value or not existing_value:
        return False, None
    if new_value == existing_value:
        return False, None

    new_lower = str(new_value).strip().lower()
    old_lower = str(existing_value).strip().lower()

    # ① 显式互斥词对
    for a, b in _CONFLICT_PAIRS:
        if (new_lower == a and old_lower == b) or (new_lower == b and old_lower == a):
            return True, f"互斥值冲突：{existing_value} vs {new_value}"
        # 也检查包含关系（"已工作" vs "在职中"）
        if a in new_lower and b in old_lower:
            return True, f"互斥值冲突：{existing_value} vs {new_value}"
        if b in new_lower and a in old_lower:
            return True, f"互斥值冲突：{existing_value} vs {new_value}"

    # ② 同 key 不同值 —— 疑似冲突
    if str(key).strip():
        return True, f"同 key 不同值：{existing_value} vs {new_value}"
    return False, None


# ---------------------------------------------------------------------------
# 治理结果
# ---------------------------------------------------------------------------
class GovernanceAction(StrEnum):
    """治理动作。"""

    ACCEPT = "accept"          # 通过
    REDACTED = "redacted"      # 已脱敏后通过
    REJECT_VOLATILE = "reject_volatile"      # 实时业务事实，拒绝
    REJECT_EMPTY = "reject_empty"            # 空内容，拒绝
    REJECT_SENSITIVE = "reject_sensitive"    # 敏感信息过多，拒绝
    MERGED = "merged"          # 与已有事实合并（按优先级）
    REJECT_LOWER_PRIORITY = "reject_lower_priority"  # 来源优先级更低，拒绝


@dataclass
class GovernanceResult:
    """一次治理的结果。"""

    action: GovernanceAction
    content: str = ""
    reason: str = ""
    # 被判定为实时业务事实的类别
    volatile_category: str | None = None
    # 冲突说明
    conflict: str | None = None
    # 来源
    source: str = MemorySource.SESSION

    @property
    def accepted(self) -> bool:
        return self.action in (
            GovernanceAction.ACCEPT,
            GovernanceAction.REDACTED,
            GovernanceAction.MERGED,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": str(self.action),
            "reason": self.reason,
            "volatile_category": self.volatile_category,
            "conflict": self.conflict,
            "source": self.source,
            "accepted": self.accepted,
        }


# ---------------------------------------------------------------------------
# 治理器
# ---------------------------------------------------------------------------
class MemoryGovernance:
    """长期记忆写入前的治理器。

    用法::

        gov = MemoryGovernance()
        result = gov.govern(summary="...", source="session")
        if result.accepted:
            store.save_summary(..., summary=result.content)
    """

    def __init__(self, *, max_chars: int = 4000, redact_enabled: bool = True) -> None:
        self.max_chars = max_chars
        self.redact_enabled = redact_enabled

    # -- 情景记忆 -----------------------------------------------------------
    def govern_summary(
        self,
        summary: str,
        *,
        source: str = MemorySource.SESSION,
    ) -> GovernanceResult:
        """治理一条情景记忆（会话摘要）。

        情景记忆是**整段会话结论**，比单条事实更容易夹带实时业务事实
        （"我帮您查了订单 A123，目前显示已发货"）—— 所以这里也过滤。
        """
        if not summary or not summary.strip():
            return GovernanceResult(
                action=GovernanceAction.REJECT_EMPTY,
                reason="摘要为空",
                source=source,
            )

        content = summary.strip()
        volatile, category = is_volatile_fact(content)
        if volatile:
            return GovernanceResult(
                action=GovernanceAction.REJECT_VOLATILE,
                reason=f"包含实时业务事实（{category}），不适合写入长期记忆",
                volatile_category=category,
                source=source,
            )

        redacted = False
        if self.redact_enabled:
            cleaned = redact(content)
            if cleaned != content:
                redacted = True
                content = cleaned

        if len(content) > self.max_chars:
            content = content[: self.max_chars]

        return GovernanceResult(
            action=GovernanceAction.REDACTED if redacted else GovernanceAction.ACCEPT,
            content=content,
            reason="已脱敏" if redacted else "通过",
            source=source,
        )

    # -- 语义事实 -----------------------------------------------------------
    def govern_fact(
        self,
        key: str,
        value: str,
        *,
        source: str = MemorySource.SESSION,
        existing: dict[str, Any] | None = None,
    ) -> GovernanceResult:
        """治理一条语义事实（稳定偏好）。

        参数
            key: 事实键
            value: 事实值
            source: 来源（决定冲突时的优先级）
            existing: 已存在的同 key 事实（含 value / source），None 表示没有

        流程：脱敏 → 业务事实过滤 → 冲突检测 → 按来源优先级合并。
        """
        if not key or not key.strip():
            return GovernanceResult(
                action=GovernanceAction.REJECT_EMPTY,
                reason="事实键为空",
                source=source,
            )
        if not value or not value.strip():
            return GovernanceResult(
                action=GovernanceAction.REJECT_EMPTY,
                reason="事实值为空",
                source=source,
            )

        content = value.strip()

        # ① 脱敏
        redacted = False
        if self.redact_enabled:
            cleaned = redact(content)
            if cleaned != content:
                redacted = True
                content = cleaned

        # ② 实时业务事实过滤
        volatile, category = is_volatile_fact(f"{key} {content}")
        if volatile:
            return GovernanceResult(
                action=GovernanceAction.REJECT_VOLATILE,
                reason=f"包含实时业务事实（{category}），不应作为稳定事实保存",
                volatile_category=category,
                source=source,
            )

        # ③ 冲突检测 + ④ 来源优先级裁决
        if existing:
            old_value = str(existing.get("value") or "")
            old_source = str(existing.get("source") or MemorySource.SESSION)
            conflict, detail = detect_conflict(key, content, old_value)
            if conflict:
                new_priority = source_priority(source)
                old_priority = source_priority(old_source)
                if new_priority > old_priority:
                    return GovernanceResult(
                        action=GovernanceAction.MERGED,
                        content=content,
                        reason=f"来源优先级更高（{source} > {old_source}），覆盖旧值：{detail}",
                        conflict=detail,
                        source=source,
                    )
                return GovernanceResult(
                    action=GovernanceAction.REJECT_LOWER_PRIORITY,
                    reason=f"与已有事实冲突且来源优先级更低（{source} <= {old_source}），保留旧值：{detail}",
                    conflict=detail,
                    source=source,
                )

        return GovernanceResult(
            action=GovernanceAction.REDACTED if redacted else GovernanceAction.ACCEPT,
            content=content,
            reason="已脱敏" if redacted else "通过",
            source=source,
        )


# 全局默认治理器
_governance: MemoryGovernance | None = None


def get_governance() -> MemoryGovernance:
    """获取全局默认治理器。"""
    global _governance
    if _governance is None:
        _governance = MemoryGovernance()
    return _governance
