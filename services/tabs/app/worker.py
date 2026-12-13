"""Consumer, outbox relay, saga recovery and provider webhook delivery in separate supervised processes."""

import json
import multiprocessing
import os
import time
from datetime import datetime
from uuid import UUID

import pika
from pydantic import BaseModel, Field, model_validator
from .db import connect
from .ledger import apply_event
from .payments import advance_payment, advance_refund
from .webhooks import deliver_due
from .main import logger

PUB_ID = os.getenv("PUB_ID", "pub-1")
QUEUE = "tabs.ordering-events"
DLQ = QUEUE + ".dlq"


class Item(BaseModel):
    menu_item_id: UUID
    item_name: str
    quantity: int = Field(gt=0, strict=True)
    unit_price: int = Field(ge=0, strict=True)


class Placed(BaseModel):
    order_id: UUID
    table_id: str
    total: int = Field(ge=0, le=9223372036854775807, strict=True)
    items: list[Item] = Field(min_length=1)

    @model_validator(mode="after")
    def check_total(self):
        if sum(item.quantity * item.unit_price for item in self.items) != self.total:
            raise ValueError("order total does not match items")
        return self


def heartbeat(name):
    with connect() as conn:
        conn.execute(
            """INSERT INTO worker_health(name) VALUES (%s)
            ON CONFLICT(name) DO UPDATE SET heartbeat_at=now()""",
            (name,),
        )


def broker():
    parameters = pika.URLParameters(os.environ["RABBITMQ_URL"])
    parameters.socket_timeout = 3
    parameters.blocked_connection_timeout = 3
    parameters.connection_attempts = 1
    return pika.BlockingConnection(parameters)


def consume_pass():
    with broker() as connection:
        channel = connection.channel()
        channel.exchange_declare(
            exchange="ordering.events", exchange_type="topic", durable=True
        )
        channel.queue_declare(queue=DLQ, durable=True)
        channel.queue_declare(
            queue=QUEUE,
            durable=True,
            arguments={
                "x-queue-type": "quorum",
                "x-delivery-limit": 2,
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": DLQ,
            },
        )
        channel.queue_bind(queue=QUEUE, exchange="ordering.events", routing_key="#")
        while True:
            method, properties, body = channel.basic_get(QUEUE, auto_ack=False)
            if method is None:
                heartbeat("consumer")
                connection.process_data_events(time_limit=0.2)
                time.sleep(0.2)
                continue
            try:
                event = json.loads(body)
                UUID(event["message_id"])
                if event["pub_id"] != PUB_ID or event["version"] != 1:
                    raise ValueError("unsupported pub or version")
                if event["type"] not in ("OrderPlaced", "OrderCancelled"):
                    logger.info("ignored unrelated ordering event")
                else:
                    payload = event["payload"]
                    UUID(payload["order_id"])
                    table = payload["table_id"]
                    if (
                        not isinstance(table, str)
                        or not table.isascii()
                        or not table.isdecimal()
                        or not 1 <= int(table) <= int(os.getenv("TABLE_COUNT", "40"))
                    ):
                        raise ValueError("invalid table_id")
                    if event["type"] == "OrderPlaced":
                        Placed.model_validate(payload)
                        if (
                            datetime.fromisoformat(
                                event["occurred_at"].replace("Z", "+00:00")
                            ).tzinfo
                            is None
                        ):
                            raise ValueError("occurred_at must have timezone")
                    outcome = apply_event(event)
                    logger.info(
                        "order event " + outcome,
                        extra={
                            "order_id": payload["order_id"],
                            "trace_id": event.get("traceparent"),
                        },
                    )
                channel.basic_ack(method.delivery_tag)
            except Exception:
                logger.exception("order event failed; bounded broker retry")
                channel.basic_reject(method.delivery_tag, requeue=True)
                connection.process_data_events(time_limit=0.1)
                time.sleep(0.5)
            heartbeat("consumer")


def relay_pass():
    with broker() as connection:
        channel = connection.channel()
        channel.exchange_declare(
            exchange="tabs.events", exchange_type="topic", durable=True
        )
        channel.confirm_delivery()
        while True:
            with connect() as conn:
                rows = conn.execute(
                    """SELECT * FROM outbox WHERE published_at IS NULL
                    ORDER BY created_at,id LIMIT 20 FOR UPDATE SKIP LOCKED"""
                ).fetchall()
                for row in rows:
                    traceparent = (
                        row["traceparent"]
                        or f'00-{UUID(int=row["id"].int).hex}-{row["id"].hex[:16]}-01'
                    )
                    event = {
                        "message_id": str(row["id"]),
                        "correlation_id": str(row["correlation_id"]),
                        "pub_id": PUB_ID,
                        "type": row["event_type"],
                        "version": 1,
                        "occurred_at": row["created_at"]
                        .isoformat()
                        .replace("+00:00", "Z"),
                        "traceparent": traceparent,
                        "payload": row["payload"],
                    }
                    channel.basic_publish(
                        exchange="tabs.events",
                        routing_key=str(row["correlation_id"]),
                        body=json.dumps(event).encode(),
                        properties=pika.BasicProperties(
                            delivery_mode=2,
                            content_type="application/json",
                            message_id=str(row["id"]),
                            correlation_id=str(row["correlation_id"]),
                            type=row["event_type"],
                            headers={
                                "pub_id": PUB_ID,
                                "version": 1,
                                "traceparent": traceparent,
                            },
                        ),
                    )
                    conn.execute(
                        "UPDATE outbox SET published_at=now() WHERE id=%s", (row["id"],)
                    )
            heartbeat("relay")
            connection.process_data_events(time_limit=0.2)
            time.sleep(0.3)


def recovery_pass():
    while True:
        with connect() as conn:
            payments = conn.execute(
                "SELECT id FROM payments WHERE status IN ('preparing','pending','captured','declined') ORDER BY created_at LIMIT 20"
            ).fetchall()
            refunds = conn.execute(
                "SELECT id FROM refunds WHERE status='pending' ORDER BY created_at LIMIT 20"
            ).fetchall()
        for row in payments:
            advance_payment(row["id"])
            heartbeat("recovery")
        for row in refunds:
            advance_refund(row["id"])
            heartbeat("recovery")
        heartbeat("recovery")
        time.sleep(float(os.getenv("RECOVERY_INTERVAL_S", "2")))


def webhook_pass():
    """Simulated provider: post due webhooks, retrying failures with backoff."""
    while True:
        deliver_due()
        heartbeat("webhooks")
        time.sleep(float(os.getenv("WEBHOOK_POLL_INTERVAL_S", "0.5")))


def run_forever(name, operation):
    while True:
        try:
            operation()
        except Exception:
            logger.exception(name + " worker reconnecting")
            time.sleep(2)


def main():
    processes = [
        multiprocessing.Process(target=run_forever, args=(name, operation))
        for name, operation in [
            ("consumer", consume_pass),
            ("relay", relay_pass),
            ("recovery", recovery_pass),
            ("webhooks", webhook_pass),
        ]
    ]
    for process in processes:
        process.start()
    while all(process.is_alive() for process in processes):
        time.sleep(1)
    for process in processes:
        process.terminate()
        process.join(timeout=5)
    raise SystemExit(1)


if __name__ == "__main__":
    main()
