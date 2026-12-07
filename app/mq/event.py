"""客服工单事件契约：MQ 消息体定义。

2026-12 改造说明
----------------
原实现是"情感关怀事件"（咨询完成 → 建回访 → 回访完成）。
情感业务整体移除后，机制保留、语义改写为**客服工单闭环**：

    会话结束 → 建工单 → SLA 超时催办 → 工单关闭后满意度回访

三类事件对应闭环的三个节点：
- `TICKET_CREATED`     会话结束，发起工单创建
- `SLA_TIMEOUT`        按 SLA 到期，催办（延迟队列 TTL 触发）
- `TICKET_CLOSED`      工单关闭，发起满意度回访

`event_id` 用 uuid4，作为幂等键：同一条事件被重复消费时，下游凭它查重，
避免重复建单。

工单事件**必须携带客户 ID 与工单 ID**用于审计。
"""
from dataclasses import asdict, dataclass
from typing import Any
import json
import uuid


@dataclass(frozen=True)
class CustomerCareEvent:
    """客服工单事件。"""

    event_id: str          # 幂等键：重复投递时下游凭此去重
    event_type: str
    user_id: str           # 客户 ID（审计用）
    ticket_id: str | None = None      # 工单 ID（审计用）
    conversation_id: str | None = None  # 关联会话 ID

    # 三类事件对应工单闭环的三个节点
    TICKET_CREATED = "TICKET_CREATED"
    SLA_TIMEOUT = "SLA_TIMEOUT"
    TICKET_CLOSED = "TICKET_CLOSED"

    @classmethod
    def ticket_created(
        cls,
        user_id: str,
        ticket_id: str,
        conversation_id: str | None = None,
    ) -> "CustomerCareEvent":
        return cls(
            str(uuid.uuid4()),
            cls.TICKET_CREATED,
            user_id,
            ticket_id=ticket_id,
            conversation_id=conversation_id,
        )

    @classmethod
    def sla_timeout(
        cls,
        user_id: str,
        ticket_id: str,
        conversation_id: str | None = None,
    ) -> "CustomerCareEvent":
        return cls(
            str(uuid.uuid4()),
            cls.SLA_TIMEOUT,
            user_id,
            ticket_id=ticket_id,
            conversation_id=conversation_id,
        )

    @classmethod
    def ticket_closed(
        cls,
        user_id: str,
        ticket_id: str,
        conversation_id: str | None = None,
    ) -> "CustomerCareEvent":
        return cls(
            str(uuid.uuid4()),
            cls.TICKET_CLOSED,
            user_id,
            ticket_id=ticket_id,
            conversation_id=conversation_id,
        )

    def to_bytes(self) -> bytes:
        return json.dumps(asdict(self), ensure_ascii=False).encode("utf-8")

    @classmethod
    def from_bytes(cls, body: bytes) -> "CustomerCareEvent":
        data: dict[str, Any] = json.loads(body.decode("utf-8"))
        return cls(**data)
