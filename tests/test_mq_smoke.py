"""S2 冒烟：RabbitMQ 链路（发布 -> 消费）回归验证。

需要真实 RabbitMQ，标记为 integration。
"""
from __future__ import annotations

import time
import uuid

import pytest

pytestmark = pytest.mark.integration


def test_publish_and_consume_event():
    """验证情感关怀事件链路未被第二阶段改动破坏。"""
    from app.mq.event import EmotionalCareEvent
    from app.mq.publisher import EmotionalCareEventPublisher

    event = EmotionalCareEvent.consultation_completed(999_999, "user-smoke")
    publisher = EmotionalCareEventPublisher()
    publisher.publish(event)

    # 消费端不直接跑（会连库），这里只验证消息成功落到队列
    import pika

    from app.config import RABBITMQ_URL
    from app.mq.publisher import QUEUE_NAME

    connection = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
    try:
        channel = connection.channel()
        method, _, body = channel.basic_get(queue=QUEUE_NAME, auto_ack=False)
        assert method is not None, "队列中应有刚发布的消息"
        received = EmotionalCareEvent.from_bytes(body)
        assert received.event_id == event.event_id
        assert received.consultation_id == 999_999
        channel.basic_ack(method.delivery_tag)
    finally:
        connection.close()


def test_run_state_store_roundtrip():
    """运行态存储：save/get/delete（ask_human 续跑依赖它）。"""
    from app.agent.run_state_store import AgentRunState, run_state_store
    from app.schema import AgentState, Message

    run_id = f"smoke-{uuid.uuid4().hex[:8]}"
    run_state_store.save(AgentRunState(
        run_id=run_id,
        memory=[Message.user_message("hi")],
        steps=2,
        state=AgentState.WAITING_FOR_HUMAN,
        pending_tool_calls=[{"id": "c1", "type": "function",
                            "function": {"name": "ask_human", "arguments": "{}"}}],
        chat_id="chat-1",
    ))
    loaded = run_state_store.get(run_id)
    assert loaded is not None
    assert loaded.steps == 2
    assert len(loaded.memory) == 1
    assert loaded.pending_tool_calls[0]["function"]["name"] == "ask_human"

    run_state_store.delete(run_id)
    assert run_state_store.get(run_id) is None
