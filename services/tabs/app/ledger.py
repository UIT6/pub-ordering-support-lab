"""Transactional bill projection and message deduplication."""

import json
from uuid import UUID, uuid4

from .db import connect


def lock_table(conn, table_id):
    conn.execute("SELECT pg_advisory_xact_lock(41722, %s)", (int(table_id),))


def open_tab(conn, table_id):
    return conn.execute(
        """
        INSERT INTO tabs(id,table_id) VALUES (%s,%s)
        ON CONFLICT(table_id) WHERE status IN ('open','settling')
        DO UPDATE SET table_id=EXCLUDED.table_id RETURNING *
    """,
        (uuid4(), table_id),
    ).fetchone()


def assign_pending(conn, table_id):
    lock_table(conn, table_id)
    pending = conn.execute(
        """SELECT order_id FROM tab_orders
        WHERE table_id=%s AND tab_id IS NULL AND placed_at IS NOT NULL""",
        (table_id,),
    ).fetchall()
    if not pending:
        return
    tab = open_tab(conn, table_id)
    if tab["status"] == "open":
        conn.execute(
            """UPDATE tab_orders SET tab_id=%s
            WHERE table_id=%s AND tab_id IS NULL AND placed_at IS NOT NULL""",
            (tab["id"], table_id),
        )


def apply_event(envelope):
    kind = envelope["type"]
    payload = envelope["payload"]
    order_id = UUID(payload["order_id"])
    table = str(int(payload["table_id"]))
    with connect() as conn:
        lock_table(conn, table)
        inserted = conn.execute(
            """INSERT INTO processed_messages(message_id) VALUES (%s)
            ON CONFLICT DO NOTHING RETURNING message_id""",
            (UUID(envelope["message_id"]),),
        ).fetchone()
        if not inserted:
            return "duplicate"
        if kind == "OrderPlaced":
            conn.execute(
                """
                INSERT INTO tab_orders(order_id,table_id,amount,items,placed_at)
                VALUES (%s,%s,%s,%s::jsonb,%s)
                ON CONFLICT(order_id) DO UPDATE SET
                    amount=CASE WHEN tab_orders.placed_at IS NULL THEN EXCLUDED.amount ELSE tab_orders.amount END,
                    items=CASE WHEN tab_orders.placed_at IS NULL THEN EXCLUDED.items ELSE tab_orders.items END,
                    placed_at=COALESCE(tab_orders.placed_at,EXCLUDED.placed_at)
            """,
                (
                    order_id,
                    table,
                    payload["total"],
                    json.dumps(payload["items"]),
                    envelope["occurred_at"],
                ),
            )
        else:
            # A tombstone prevents cancellation-before-placement resurrecting a bill.
            conn.execute(
                """
                INSERT INTO tab_orders(order_id,table_id,cancelled,reason)
                VALUES (%s,%s,true,%s)
                ON CONFLICT(order_id) DO UPDATE SET cancelled=true,
                    reason=EXCLUDED.reason, updated_at=now()
            """,
                (
                    order_id,
                    table,
                    payload.get("cancellation_reason") or payload.get("reason"),
                ),
            )
        assign_pending(conn, table)
    return "applied"


def reconcile(conn, tab_id, snapshot):
    """Freeze exactly the queried orders; later arrivals remain for the next bill."""
    selected = [UUID(order["order_id"]) for order in snapshot["orders"]]
    conn.execute(
        "UPDATE tab_orders SET tab_id=NULL WHERE tab_id=%s AND NOT (order_id=ANY(%s))",
        (tab_id, selected),
    )
    for order in snapshot["orders"]:
        existing = conn.execute(
            "SELECT tab_id FROM tab_orders WHERE order_id=%s",
            (UUID(order["order_id"]),),
        ).fetchone()
        if existing and existing["tab_id"] and existing["tab_id"] != tab_id:
            raise ValueError("order already belongs to another tab")
        conn.execute(
            """
            INSERT INTO tab_orders(order_id,tab_id,table_id,amount,items,cancelled,placed_at)
            VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s)
            ON CONFLICT(order_id) DO UPDATE SET tab_id=EXCLUDED.tab_id,
                amount=EXCLUDED.amount,items=EXCLUDED.items,cancelled=EXCLUDED.cancelled
        """,
            (
                UUID(order["order_id"]),
                tab_id,
                snapshot["table_id"],
                order["total"],
                json.dumps(order["items"]),
                order["status"] == "cancelled",
                order["created_at"],
            ),
        )
    local = conn.execute(
        "SELECT order_id FROM tab_orders WHERE tab_id=%s", (tab_id,)
    ).fetchall()
    if {str(row["order_id"]) for row in local} != {
        row["order_id"] for row in snapshot["orders"]
    }:
        raise ValueError("bill and Ordering snapshot do not match")


def read_tab(conn, tab_id):
    tab = conn.execute("SELECT * FROM tabs WHERE id=%s", (tab_id,)).fetchone()
    if tab is None:
        return None
    orders = conn.execute(
        """SELECT order_id, amount, items, cancelled, reason
        FROM tab_orders WHERE tab_id=%s ORDER BY placed_at, order_id""",
        (tab_id,),
    ).fetchall()
    payments = conn.execute(
        """SELECT id,status,amount,last_error,created_at FROM payments
        WHERE tab_id=%s ORDER BY created_at""",
        (tab_id,),
    ).fetchall()
    refunds = conn.execute(
        """SELECT r.id,r.payment_id,r.amount,r.reason,r.status,r.created_at
        FROM refunds r JOIN payments p ON p.id=r.payment_id
        WHERE p.tab_id=%s ORDER BY r.created_at""",
        (tab_id,),
    ).fetchall()
    return {
        **tab,
        "currency": "EUR",
        "total": sum(row["amount"] for row in orders if not row["cancelled"]),
        "orders": orders,
        "payments": payments,
        "refunds": refunds,
    }


def queue_event(conn, event_type, payload, correlation_id):
    conn.execute(
        """INSERT INTO outbox(id,event_type,payload,correlation_id)
        VALUES (%s,%s,%s::jsonb,%s)""",
        (uuid4(), event_type, json.dumps(payload), correlation_id),
    )
