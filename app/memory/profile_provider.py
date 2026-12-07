"""客户上下文（Customer Context）的可插拔画像提供者。

    11|
2026-12 改造说明
----------------
原实现在这里读取 `EmotionProfile`（情感画像）并 always 注入提示词。
情感业务已整体移除，本模块把"画像"抽象成**可插拔的 Profile Provider**：

- 阶段 1：默认使用 `NullProfileProvider`（不读任何业务库，返回空画像），
  记忆上下文中不再出现任何情感字段；
- 阶段 4：接入 CRM（经 `CustomerPort`）后，用 `CustomerProfileProvider`
  提供**脱敏摘要**（会员等级、历史工单数、投诉偏好、常用联系方式掩码）。

设计约束（与目标架构一致）：
- **只放脱敏摘要**：完整手机号、地址、订单信息一律不进入提示词；
- **best-effort**：Provider 抛异常时降级为空画像，绝不影响对话主链路；
- 不引入新框架，纯 Python Protocol。
"""
from __future__ import annotations

import logging
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


# 客户上下文中允许出现的键（白名单，防止实现方把实时业务事实塞进提示词）
ALLOWED_PROFILE_KEYS: tuple[str, ...] = (
    "membership_level",       # 会员等级
    "ticket_count",           # 历史工单数
    "complaint_preference",   # 投诉偏好（脱敏摘要）
    "preferred_contact",      # 常用联系方式（掩码）
    "service_notes",          # 其他稳定偏好摘要
)


@runtime_checkable
class ProfileProvider(Protocol):
    """画像提供者协议。

    实现方需返回**脱敏摘要**；字段不在 `ALLOWED_PROFILE_KEYS` 里的会被丢弃。
    """

    def load_profile(self, user_id: str) -> dict[str, Any]:
        """返回该用户的画像摘要（脱敏）。失败时返回空 dict。"""
        ...


class NullProfileProvider:
    """默认实现：不提供任何画像。

    阶段 1 尚未接入 CRM 时使用，保证提示词里不出现任何未脱敏的业务数据。
    """

    def load_profile(self, user_id: str) -> dict[str, Any]:
        return {}


class StaticProfileProvider:
    """从固定字典读画像（测试与离线联调用）。"""

    def __init__(self, profiles: dict[str, dict[str, Any]] | None = None) -> None:
        self._profiles = dict(profiles or {})

    def set(self, user_id: str, profile: dict[str, Any]) -> None:
        self._profiles[user_id] = dict(profile)

    def load_profile(self, user_id: str) -> dict[str, Any]:
        return dict(self._profiles.get(user_id, {}))


def sanitize_profile(profile: dict[str, Any] | None) -> dict[str, Any]:
    """按白名单过滤画像键，丢弃未授权字段。"""
    if not profile:
        return {}
    return {
        key: value
        for key, value in profile.items()
        if key in ALLOWED_PROFILE_KEYS and value not in (None, "", [], {})
    }


def render_customer_context(profile: dict[str, Any] | None) -> list[str]:
    """把画像渲染成注入提示词的文本行（脱敏摘要）。

    情感字段（情绪评分/情绪标签/压力等级等）不再支持，也不再输出。
    """
    safe = sanitize_profile(profile)
    if not safe:
        return []

    lines = ["## 客户上下文"]
    level = safe.get("membership_level")
    if level:
        lines.append(f"- 会员等级：{level}")
    ticket_count = safe.get("ticket_count")
    if ticket_count is not None:
        lines.append(f"- 历史工单数：{ticket_count}")
    preference = safe.get("complaint_preference")
    if preference:
        lines.append(f"- 投诉偏好：{preference}")
    contact = safe.get("preferred_contact")
    if contact:
        lines.append(f"- 常用联系方式：{contact}")
    notes = safe.get("service_notes")
    if notes:
        lines.append(f"- 服务备注：{notes}")
    return lines
