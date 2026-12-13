"""Order stub: a small stand-in for the team's Ordering service.

Tabs needs two things from Ordering:
  1. `OrderPlaced` events on the `ordering.events` topic exchange, and
  2. `GET /orders?table_id=..&limit=..` at checkout, to reconcile the bill.

This stub provides both so Tabs can run on its own. Orders are marked `completed`
straight away (there is no kitchen here). Data is synthetic and kept in SQLite.
"""

import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timezone
from uuid import uuid4

import pika
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

PUB_ID = os.getenv("PUB_ID", "pub-1")
RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/")
DB_PATH = os.getenv("ORDER_STUB_DB", "/data/orders.db")

logging.basicConfig(level="INFO", format='{"service":"order-stub","msg":"%(message)s"}')
log = logging.getLogger("order-stub")
# pika logs every connection open/close at INFO, including "error=None"; keep only real problems.
logging.getLogger("pika").setLevel(logging.WARNING)

MENU = {
    "lager": ("b2029bc4-157c-4c25-97b5-28f4b003ed60", "House Lager (Pint)", 600),
    "stout": ("5a1c3e0f-2b7d-4f8e-9c61-0d4a7b2e9f13", "Stout (Pint)", 650),
    "chips": ("e5d0f3b8-6a1c-4d27-b0f4-2c8e71a59c17", "Fish & Chips", 1450),
}

_lock = threading.Lock()


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, table_id TEXT, "
        "status TEXT, total INTEGER, items TEXT, created_at TEXT)"
    )
    return conn


class Line(BaseModel):
    item: str = Field(description="lager, stout or chips")
    quantity: int = Field(gt=0, le=20)


class NewOrder(BaseModel):
    table_id: str
    lines: list[Line] = Field(min_length=1)


app = FastAPI(title=f"order-stub ({PUB_ID})")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/menu")
def menu():
    return {key: {"name": name, "unit_price": price} for key, (_, name, price) in MENU.items()}


@app.post("/orders", status_code=201)
def place_order(body: NewOrder):
    if not body.table_id.isdecimal() or not 1 <= int(body.table_id) <= 40:
        raise HTTPException(422, "table_id must be 1-40")
    items = []
    for line in body.lines:
        if line.item not in MENU:
            raise HTTPException(422, f"unknown item {line.item}")
        menu_id, name, price = MENU[line.item]
        items.append({"menu_item_id": menu_id, "item_name": name,
                      "quantity": line.quantity, "unit_price": price})
    order_id = str(uuid4())
    total = sum(i["quantity"] * i["unit_price"] for i in items)
    created_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    event = {
        "message_id": str(uuid4()),
        "correlation_id": order_id,
        "traceparent": f"00-{uuid4().hex}-{uuid4().hex[:16]}-01",
        "pub_id": PUB_ID,
        "occurred_at": created_at,
        "type": "OrderPlaced",
        "version": 1,
        "payload": {"order_id": order_id, "table_id": body.table_id,
                    "total": total, "items": items},
    }
    # Publish first, then store: if RabbitMQ is down the caller gets a 503 and no
    # order exists, so Tabs and this stub never disagree about an order.
    try:
        conn = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
        try:
            ch = conn.channel()
            ch.exchange_declare("ordering.events", exchange_type="topic", durable=True)
            ch.confirm_delivery()
            ch.basic_publish(
                "ordering.events", order_id, json.dumps(event),
                pika.BasicProperties(delivery_mode=2, content_type="application/json",
                                     message_id=event["message_id"], type="OrderPlaced"),
            )
        finally:
            conn.close()
    except Exception as error:
        log.error(f"publish failed: {error}")
        raise HTTPException(503, "event broker unavailable")
    with _lock, db() as conn:
        conn.execute("INSERT INTO orders VALUES (?,?,?,?,?,?)",
                     (order_id, body.table_id, "completed", total, json.dumps(items), created_at))
    log.info(f"order {order_id} table {body.table_id} total {total}")
    return {"id": order_id, "table_id": body.table_id, "status": "completed", "total": total}


@app.get("/orders")
def list_orders(table_id: str, limit: int = 500):
    with _lock, db() as conn:
        rows = conn.execute(
            "SELECT * FROM orders WHERE table_id=? ORDER BY created_at LIMIT ?",
            (table_id, limit),
        ).fetchall()
    return {"orders": [
        {"id": r["id"], "table_id": r["table_id"], "status": r["status"],
         "total": r["total"], "items": json.loads(r["items"]), "created_at": r["created_at"]}
        for r in rows
    ]}
