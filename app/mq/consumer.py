"""消费端：独立进程，消费客服工单事件 + SLA 到期催办。

部署：python -m app.mq.consumer，与 FastAPI 主进程隔离——API 挂了消息在队列里等，
消费者挂了断线重连。
可靠性要点：
- auto_ack=False 手动确认：处理成功才 ack，异常 nack(requeue=True) 回队重试，消息不丢。
- heartbeat=30 防 TCP 连接假死；外层 while + wait(5) 实现断线自动重连。
- basic_qos(prefetch_count=1)：一次只给消费者 1 条，慢消费者不堆积、多实例时公平分发。
- 同时消费 events（工单事件）和 sla（超时催办）两个队列。
失败兜底：主队列配 x-dead-letter-exchange 指向 DLQ，消费失败 nack(requeue=False) 进 DLQ 不再无限回队；
进一步可用 TTL 重试队列做指数退避（当前为失败即进 DLQ 告警）。

2026-12 改造说明
----------------
原实现调用 `EmotionalCarePostProcessService`（情感关怀后处理），该服务随情感业务
整体移除。本模块保留消费框架（发布/消费/幂等/死信/延迟投递），
把「业务处理」抽象成可注入的 `TicketEventHandler` 协议：
- 默认实现 `SimpleTicketEventHandler`：只做幂等记账（写 `processed_event_log`），
  不产生任何文案副作用（文案生成属于阶段 7 的 handoff 流程）；
- 阶段 7 接入 handoff 后可注入更完整的处理器。
"""
import logging
import signal
import threading

import pika

from app.config import RABBITMQ_URL
from app.mq.event import CustomerCareEvent
from app.mq.publisher import QUEUE_NAME, SLA_QUEUE, WAIT_QUEUE, declare_topology

logger = logging.getLogger(__name__)


class TicketEventHandler:
    """工单事件处理器接口（可注入）。"""

    def handle(self, event: CustomerCareEvent) -> None:
        """处理一条工单事件。抛异常会让消息进 DLQ。"""
        raise NotImplementedError


class SimpleTicketEventHandler(TicketEventHandler):
    """默认处理器：只做幂等记账。

    用 `processed_event_log` 表按 event_id 去重，避免同一条事件重复消费整段逻辑。
    写失败不抛异常（幂等记账失败不应让消息无限重投）。
    """

    def handle(self, event: CustomerCareEvent) -> None:
        try:
            from app.db.models import ProcessedEventLog
            from app.db.session import SessionLocal

            with SessionLocal() as db:
                db.add(ProcessedEventLog(
                    event_id=event.event_id,
                    event_type=event.event_type,
                ))
                db.commit()
        except Exception:
            logger.exception("record processed event failed id=%s", event.event_id)
            return
        logger.info(
            "processed ticket event id=%s type=%s ticket=%s user=%s",
            event.event_id, event.event_type, event.ticket_id, event.user_id,
        )


class CustomerCareEventConsumer:
    """客服工单事件消费者。"""

    def __init__(
        self,
        url: str | None = None,
        queue_name: str = QUEUE_NAME,
        handler: TicketEventHandler | None = None,
    ):
        self.url = url or RABBITMQ_URL
        if not self.url:
            raise RuntimeError("RABBITMQ_URL is not configured")
        self.queue_name = queue_name
        self.handler = handler or SimpleTicketEventHandler()
        self._stopping = threading.Event()  # 优雅停机信号
        self._connection = None

    def stop(self) -> None:
        """优雅停机：置停止位 + 在 pika 的事件线程里安全关闭连接。"""
        self._stopping.set()
        if self._connection and self._connection.is_open:
            # pika 的 BlockingConnection 不是线程安全的，跨线程关闭必须走 add_callback_threadsafe
            self._connection.add_callback_threadsafe(self._connection.close)

    def run_forever(self) -> None:
        parameters = pika.URLParameters(self.url)
        parameters.heartbeat = 30  # 防 TCP 假死：30s 心跳探活
        parameters.blocked_connection_timeout = 10
        while not self._stopping.is_set():
            try:
                self._connection = pika.BlockingConnection(parameters)
                channel = self._connection.channel()
                declare_topology(channel)  # 声明主队列+DLQ+延迟队列（含 x-dead-letter 配置）
                channel.basic_qos(prefetch_count=1)  # 公平分发：每次只投 1 条给本消费者
                channel.basic_consume(queue=self.queue_name, on_message_callback=self._on_message, auto_ack=False)
                channel.basic_consume(queue=SLA_QUEUE, on_message_callback=self._on_sla, auto_ack=False)
                logger.info("customer care consumer started queues=%s,%s", self.queue_name, SLA_QUEUE)
                channel.start_consuming()
            except Exception:
                if not self._stopping.is_set():
                    logger.exception("customer care consumer connection failed; retrying")
                    self._stopping.wait(5)  # 断线 5 秒后重连，避免狂重连
            finally:
                if self._connection and self._connection.is_open:
                    self._connection.close()
                self._connection = None

    def _on_message(self, channel, method, properties, body: bytes) -> None:
        """工单事件回调：反序列化 -> 跑业务 -> 成功 ack / 异常进 DLQ。"""
        try:
            event = CustomerCareEvent.from_bytes(body)
            self.handler.handle(event)
        except Exception:
            # 失败转 DLQ（requeue=False）：消息经主队列的 x-dead-letter-exchange 进
            # customer_care_events_dlq，不再无限回队。
            logger.exception("failed ticket event delivery_tag=%s -> DLQ", method.delivery_tag)
            channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return
        channel.basic_ack(delivery_tag=method.delivery_tag)  # 成功才 ack，消息从队列移除

    def _on_sla(self, channel, method, properties, body: bytes) -> None:
        """SLA 超时催办回调：消息从 WAIT_QUEUE 死信路由到 SLA_QUEUE 后触发。"""
        try:
            event = CustomerCareEvent.from_bytes(body)
            self.handler.handle(event)
            logger.info("fired sla timeout id=%s ticket=%s", event.event_id, event.ticket_id)
        except Exception:
            # 同 _on_message：失败转 sla_dlq，不再无限回队
            logger.exception("failed sla timeout delivery_tag=%s -> DLQ", method.delivery_tag)
            channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            return
        channel.basic_ack(delivery_tag=method.delivery_tag)


def main() -> None:
    consumer = CustomerCareEventConsumer()

    def request_stop(*_args):
        consumer.stop()

    signal.signal(signal.SIGINT, request_stop)   # Ctrl-C 优雅停机
    signal.signal(signal.SIGTERM, request_stop)  # 容器/kill 发 SIGTERM 也优雅停机
    consumer.run_forever()


if __name__ == "__main__":
    main()
