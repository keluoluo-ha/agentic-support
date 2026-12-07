"""生产端：发布客服工单事件 + 声明 MQ 拓扑（含延迟 + 死信兜底）。

可靠性要点：
- 队列 durable=True、消息 delivery_mode=Persistent：都落盘，Broker 重启不丢消息。
- message_id=event_id：作为幂等键传给 Broker 和下游。
- publisher confirm：confirm_delivery() 后 basic_publish 会等 Broker 确认落盘，未确认抛异常可重发。
- 发布为短连接（建连即发即关）：低频事件场景开销可忽略，代码最简；高 QPS 再换连接池。
延迟催办：TTL + 死信路由原生方案（不依赖 rabbitmq_delayed_message_exchange 插件），
见 publish_sla_timeout。
死信兜底：主队列配 x-dead-letter-exchange 指向 DLQ，消费失败 nack(requeue=False) 进 DLQ 不再无限回队。

2026-12 改造说明
----------------
队列名由 `emotional_care_*` 改为 `customer_care_*`。
旧的 `emotional_care_*` 队列仍在 Broker 上存在，
需由运维用 `scripts/migration_s4_drop_emotional_queues.py` 显式删除
（删除动作不可恢复，已在阶段 1 单独确认后执行）。
"""
import logging
from datetime import datetime, timezone

import pika

from app.config import RABBITMQ_URL
from app.mq.event import CustomerCareEvent

logger = logging.getLogger(__name__)
QUEUE_NAME = "customer_care_events"
SLA_QUEUE = "customer_care_sla_reminders"
# 无消费者的等待队列：消息在此按 per-message TTL 停留，到期后经死信路由投递到 SLA_QUEUE
WAIT_QUEUE = "customer_care_delay_wait"
# 死信交换机 + 各队列的死信告警队列(DLQ)：消费失败的消息进 DLQ，不再无限回队
DLQ_EXCHANGE = "customer_care_dlx"
EVENTS_DLQ = "customer_care_events_dlq"
SLA_DLQ = "customer_care_sla_reminders_dlq"

# 旧情感队列名（迁移脚本使用，用于显式删除）
LEGACY_QUEUE_NAMES = (
    "emotional_care_events",
    "emotional_care_reminders",
    "emotional_care_delay_wait",
    "emotional_care_events_dlq",
    "emotional_care_reminders_dlq",
)
LEGACY_DLX_EXCHANGE = "emotional_care_dlx"


def declare_topology(channel) -> None:
    """声明完整拓扑：events/sla 主队列 + 各自 DLQ + 延迟等待队列。

    主队列配 x-dead-letter-exchange=DLQ_EXCHANGE：消费失败时 nack(requeue=False) 让消息进 DLQ。
    WAIT_QUEUE 用默认交换机("")死信到 SLA_QUEUE：这是延迟投递机制(TTL 到期变死信)。
    注意：队列 args 变更后，已存在的旧队列会因 inequivalent args 报错，需先删旧队列。
    """
    channel.exchange_declare(exchange=DLQ_EXCHANGE, exchange_type="direct", durable=True)

    # events 队列 + 其 DLQ
    channel.queue_declare(queue=EVENTS_DLQ, durable=True)
    channel.queue_bind(queue=EVENTS_DLQ, exchange=DLQ_EXCHANGE, routing_key=EVENTS_DLQ)
    channel.queue_declare(
        queue=QUEUE_NAME,
        durable=True,
        arguments={
            "x-dead-letter-exchange": DLQ_EXCHANGE,
            "x-dead-letter-routing-key": EVENTS_DLQ,
        },
    )

    # SLA 催办队列 + 其 DLQ
    channel.queue_declare(queue=SLA_DLQ, durable=True)
    channel.queue_bind(queue=SLA_DLQ, exchange=DLQ_EXCHANGE, routing_key=SLA_DLQ)
    channel.queue_declare(
        queue=SLA_QUEUE,
        durable=True,
        arguments={
            "x-dead-letter-exchange": DLQ_EXCHANGE,
            "x-dead-letter-routing-key": SLA_DLQ,
        },
    )

    # 延迟等待队列：无消费者，TTL 到期死信到 SLA_QUEUE（走默认交换机，routing_key 即队列名）
    channel.queue_declare(
        queue=WAIT_QUEUE,
        durable=True,
        arguments={
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": SLA_QUEUE,
        },
    )


# 兼容旧引用（consumer 原来 import declare_delay_topology）
def declare_delay_topology(channel) -> None:
    declare_topology(channel)


class CustomerCareEventPublisher:
    """客服工单事件发布端。"""

    def __init__(self, url: str | None = None, queue_name: str = QUEUE_NAME):
        self.url = url or RABBITMQ_URL
        if not self.url:
            raise RuntimeError("RABBITMQ_URL is not configured")
        self.queue_name = queue_name
        self.parameters = pika.URLParameters(self.url)
        self.parameters.socket_timeout = 5
        self.parameters.blocked_connection_timeout = 5

    def publish(self, event: CustomerCareEvent) -> None:
        connection = pika.BlockingConnection(self.parameters)
        try:
            channel = connection.channel()
            declare_topology(channel)
            channel.confirm_delivery()  # 开 publisher confirm：basic_publish 会等 Broker 确认落盘
            channel.basic_publish(
                exchange="",  # 默认交换机：routing_key 即队列名
                routing_key=self.queue_name,
                body=event.to_bytes(),
                properties=pika.BasicProperties(
                    content_type="application/json",
                    delivery_mode=pika.DeliveryMode.Persistent,  # 消息落盘
                    message_id=event.event_id,  # 幂等键
                    type=event.event_type,
                ),
            )
        finally:
            connection.close()  # 短连接：低频事件，建连即发即关

    # -- 三类业务事件 -------------------------------------------------------
    def publish_ticket_created(
        self, user_id: str, ticket_id: str, conversation_id: str | None = None
    ) -> None:
        """会话结束 -> 建工单。"""
        self.publish(
            CustomerCareEvent.ticket_created(user_id, ticket_id, conversation_id)
        )

    def publish_ticket_closed(
        self, user_id: str, ticket_id: str, conversation_id: str | None = None
    ) -> None:
        """工单关闭 -> 满意度回访。"""
        self.publish(
            CustomerCareEvent.ticket_closed(user_id, ticket_id, conversation_id)
        )

    def publish_sla_timeout(
        self,
        user_id: str,
        ticket_id: str,
        fire_at: datetime,
        conversation_id: str | None = None,
    ) -> None:
        """发布一条延迟催办：到 fire_at 时刻由死信机制投递给 SLA 消费者。

        - fire_at 在未来：发到 WAIT_QUEUE，per-message TTL = (fire_at - now)；
        - fire_at 已过期：直接发到 SLA_QUEUE 立即消费。
        注意：RabbitMQ 只检查队头消息过期，per-message TTL 在队头阻塞时会延迟投递；
        低频催办场景可接受，高并发可按延迟档位拆多个等待队列。
        """
        event = CustomerCareEvent.sla_timeout(user_id, ticket_id, conversation_id)
        now = datetime.now(timezone.utc)
        fire = fire_at if fire_at.tzinfo else fire_at.replace(tzinfo=timezone.utc)
        ttl_ms = max(0, int((fire - now).total_seconds() * 1000))

        connection = pika.BlockingConnection(self.parameters)
        try:
            channel = connection.channel()
            declare_topology(channel)
            channel.confirm_delivery()  # publisher confirm：确认延迟消息已落盘
            target_queue = WAIT_QUEUE if ttl_ms > 0 else SLA_QUEUE
            basic_props = {
                "content_type": "application/json",
                "delivery_mode": pika.DeliveryMode.Persistent,
                "message_id": event.event_id,
                "type": event.event_type,
            }
            if ttl_ms > 0:
                basic_props["expiration"] = str(ttl_ms)
            channel.basic_publish(
                exchange="",
                routing_key=target_queue,
                body=event.to_bytes(),
                properties=pika.BasicProperties(**basic_props),
            )
            logger.info(
                "scheduled sla timeout ticket=%s target=%s ttl_ms=%s",
                ticket_id, target_queue, ttl_ms,
            )
        finally:
            connection.close()
