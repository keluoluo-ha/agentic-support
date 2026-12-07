"""删除旧的情感关怀 MQ 队列 / 交换机（阶段 1 迁移脚本）。

⚠️ **破坏性操作**：队列与交换机删除后不可恢复，消息会丢失。
    执行前请确认业务已切到 `customer_care_*` 队列，且旧队列里没有待处理消息。

阶段 1 的任务书要求「在用户确认前不删除服务端的旧队列」，
因此本脚本**不会自动执行** —— 必须由运维显式调用。

用法：
    python scripts/migration_s4_drop_emotional_queues.py            # 预览（不删除）
    python scripts/migration_s4_drop_emotional_queues.py --confirm   # 真正删除
"""
from __future__ import annotations

import argparse
import sys

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))

import pika

from app.config import RABBITMQ_URL
from app.mq.publisher import LEGACY_DLX_EXCHANGE, LEGACY_QUEUE_NAMES


def list_legacy_queues(channel) -> tuple[list[str], list[str]]:
    """返回（存在的旧队列名，实际存在的旧交换机名）。"""
    existing_queues = []
    for name in LEGACY_QUEUE_NAMES:
        # passive=True：不声明，只查询；队列不存在会抛 404
        try:
            channel.queue_declare(queue=name, passive=True)
            existing_queues.append(name)
        except Exception:
            pass

    existing_exchanges = []
    try:
        channel.exchange_declare(exchange=LEGACY_DLX_EXCHANGE, passive=True)
        existing_exchanges.append(LEGACY_DLX_EXCHANGE)
    except Exception:
        pass

    return existing_queues, existing_exchanges


def main() -> int:
    parser = argparse.ArgumentParser(description="删除旧的情感关怀 MQ 队列")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="真正执行删除（不加此参数只做预览）",
    )
    args = parser.parse_args()

    print(f"RabbitMQ: {RABBITMQ_URL.split('@')[-1]}")
    print(f"目标队列: {', '.join(LEGACY_QUEUE_NAMES)}")
    print(f"目标交换机: {LEGACY_DLX_EXCHANGE}")
    print()

    try:
        connection = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
        channel = connection.channel()
    except Exception as exc:  # noqa: BLE001
        print(f"[失败] 无法连接 RabbitMQ: {exc}")
        return 1

    try:
        queues, exchanges = list_legacy_queues(channel)

        if not queues and not exchanges:
            print("[跳过] 没有发现任何旧队列/交换机，可能已清理完毕。")
            return 0

        print(f"发现 {len(queues)} 个旧队列、{len(exchanges)} 个旧交换机：")
        for name in queues:
            print(f"  - 队列 {name}")
        for name in exchanges:
            print(f"  - 交换机 {name}")
        print()

        if not args.confirm:
            print("[预览模式] 未执行删除。确认无误后加上 --confirm 再运行。")
            return 0

        for name in queues:
            channel.queue_delete(queue=name)
            print(f"[已删除] 队列 {name}")
        for name in exchanges:
            channel.exchange_delete(exchange=name)
            print(f"[已删除] 交换机 {name}")

        print()
        print("[完成] 旧情感队列已清理。新队列 customer_care_* 不受影响。")
        return 0
    finally:
        try:
            connection.close()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
