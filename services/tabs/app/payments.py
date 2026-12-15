"""Durable pay-at-end orchestration and compensating refunds.

Preparing -> GET /orders reconciliation -> fixed local snapshot -> pending
-> provider capture -> succeeded. Orders outside the snapshot stay unpaid for
the next bill. Unknown provider outcomes retry the SAME provider operation ID.
"""

import logging
import os
from datetime import datetime, timezone

from .db import connect
from .gateway import call, Unavailable, Rejected
from .ledger import lock_table, reconcile, queue_event, assign_pending
from .webhooks import apply_refund_outcome
from . import stripe_provider

logger = logging.getLogger("tabs")


def get_payment(conn, payment_id):
    return conn.execute("SELECT * FROM payments WHERE id=%s", (payment_id,)).fetchone()


def set_state(payment_id, state):
    # Only a pending payment moves forward. A provider webhook may already have
    # applied the same outcome; this keeps either order safe.
    with connect() as conn:
        conn.execute(
            "UPDATE payments SET status=%s,last_error=NULL,updated_at=now() WHERE id=%s AND status='pending'",
            (state, payment_id),
        )


def fail_preparation(payment):
    with connect() as conn:
        table = conn.execute(
            "SELECT table_id FROM tabs WHERE id=%s", (payment["tab_id"],)
        ).fetchone()["table_id"]
        lock_table(conn, table)
        conn.execute(
            "UPDATE payments SET status='failed',updated_at=now() WHERE id=%s",
            (payment["id"],),
        )
        conn.execute("UPDATE tabs SET status='open' WHERE id=%s", (payment["tab_id"],))
        assign_pending(conn, table)


def advance_payment(payment_id):
    # A session lock spans HTTP calls but no database transaction does. A second
    # API request or recovery worker exits and reads the same durable operation.
    with connect() as guard:
        acquired = guard.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS ok",
            (str(payment_id),),
        ).fetchone()["ok"]
        guard.commit()
        if not acquired:
            return
        try:
            _advance_payment(payment_id)
        except (Unavailable, Rejected, ValueError) as error:
            with connect() as conn:
                conn.execute(
                    "UPDATE payments SET last_error=%s,updated_at=now() WHERE id=%s",
                    (str(error)[:200], payment_id),
                )
            logger.warning(
                "settlement waiting for recovery", extra={"payment_id": str(payment_id)}
            )


def _advance_payment(payment_id):
    with connect() as conn:
        payment = get_payment(conn, payment_id)
        table = conn.execute(
            "SELECT table_id FROM tabs WHERE id=%s", (payment["tab_id"],)
        ).fetchone()["table_id"]
    if payment["status"] == "preparing":
        limit = int(os.getenv("ORDERING_RECONCILIATION_LIMIT", "500"))
        try:
            data = call("ordering", "GET", f"/orders?table_id={table}&limit={limit}")
            if not isinstance(data.get("orders"), list):
                raise Unavailable("invalid_ordering_response")
            # GET /orders is capped and has no pagination in the current contract.
            # Refuse to charge if the result may have been truncated.
            if len(data["orders"]) >= limit:
                raise Rejected("reconciliation_history_limit")
            with connect() as conn:
                lock_table(conn, table)
                orders = []
                seen = set()
                for order in data["orders"]:
                    from uuid import UUID

                    order_id = UUID(order["id"])
                    if order_id in seen or order["table_id"] != table:
                        raise Unavailable("invalid_ordering_response")
                    seen.add(order_id)
                    previous = conn.execute(
                        "SELECT tab_id FROM tab_orders WHERE order_id=%s", (order_id,)
                    ).fetchone()
                    if (
                        previous
                        and previous["tab_id"]
                        and previous["tab_id"] != payment["tab_id"]
                    ):
                        continue
                    if order["status"] not in ("completed", "cancelled"):
                        raise Rejected("orders_not_finished")
                    amount = order["total"]
                    if (
                        type(amount) is not int
                        or amount < 0
                        or sum(
                            item["quantity"] * item["unit_price"]
                            for item in order["items"]
                        )
                        != amount
                    ):
                        raise Unavailable("invalid_ordering_amount")
                    orders.append({**order, "order_id": str(order_id)})
                if not orders:
                    raise Rejected("tab_empty")
                snapshot = {"table_id": table, "orders": orders}
                reconcile(conn, payment["tab_id"], snapshot)
                amount = sum(
                    order["total"] for order in orders if order["status"] != "cancelled"
                )
                from psycopg.types.json import Jsonb

                conn.execute(
                    "UPDATE payments SET status='pending',amount=%s,snapshot=%s,last_error=NULL WHERE id=%s",
                    (amount, Jsonb(snapshot), payment_id),
                )
            payment.update(status="pending", amount=amount, snapshot=snapshot)
        except Rejected:
            fail_preparation(payment)
            raise
    if payment["status"] == "pending":
        if stripe_provider.enabled():
            receipt = stripe_provider.charge(payment)
        else:
            receipt = call(
                "provider",
                "POST",
                "/charges",
                {
                    "id": str(payment_id),
                    "amount": payment["amount"],
                    "simulate": payment["simulate"],
                },
            )
        if receipt.get("status") not in ("succeeded", "declined"):
            raise Unavailable("invalid_provider_response")
        state = "captured" if receipt["status"] == "succeeded" else "declined"
        set_state(payment_id, state)
        payment["status"] = state
    if payment["status"] in ("captured", "declined"):
        paid = payment["status"] == "captured"
        with connect() as conn:
            lock_table(conn, table)
            # Only this operation's session-lock owner finalizes its local saga.
            conn.execute(
                "UPDATE payments SET status=%s,last_error=NULL,updated_at=now() WHERE id=%s",
                ("succeeded" if paid else "failed", payment_id),
            )
            conn.execute(
                "UPDATE tabs SET status=%s,closed_at=%s WHERE id=%s",
                (
                    "settled" if paid else "open",
                    datetime.now(timezone.utc) if paid else None,
                    payment["tab_id"],
                ),
            )
            queue_event(
                conn,
                "TabSettled" if paid else "PaymentFailed",
                {
                    "tab_id": str(payment["tab_id"]),
                    "payment_id": str(payment_id),
                    "table_id": table,
                    "amount": payment["amount"],
                    "currency": "EUR",
                },
                payment["tab_id"],
            )
            assign_pending(conn, table)


def advance_refund(refund_id):
    with connect() as guard:
        ok = guard.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS ok",
            (str(refund_id),),
        ).fetchone()["ok"]
        guard.commit()
        if not ok:
            return
        try:
            with connect() as conn:
                refund = conn.execute(
                    "SELECT * FROM refunds WHERE id=%s", (refund_id,)
                ).fetchone()
            if refund["status"] != "pending":
                return
            if stripe_provider.enabled():
                receipt = stripe_provider.refund(refund)
            else:
                receipt = call(
                    "provider",
                    "POST",
                    "/refunds",
                    {
                        "id": str(refund_id),
                        "amount": refund["amount"],
                        "reference": str(refund["payment_id"]),
                        "simulate": refund["simulate"],
                    },
                )
            if receipt.get("status") not in ("succeeded", "declined"):
                raise Unavailable("invalid_provider_response")
            succeeded = receipt["status"] == "succeeded"
            with connect() as conn:
                apply_refund_outcome(conn, refund, succeeded, source="provider response")
        except Rejected as error:
            with connect() as conn:
                conn.execute(
                    "UPDATE refunds SET status='failed',last_error=%s WHERE id=%s AND status='pending'",
                    (str(error)[:200], refund_id),
                )
        except Unavailable as error:
            with connect() as conn:
                conn.execute(
                    "UPDATE refunds SET last_error=%s WHERE id=%s",
                    (str(error)[:200], refund_id),
                )
