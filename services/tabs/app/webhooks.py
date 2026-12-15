"""Signed payment-provider webhooks.

The simulated provider tells Tabs about each charge or refund outcome with an
HTTP POST, the way real payment providers do. Delivery is at least once:

* Provider side: the webhook row is written in the same transaction as the
  provider operation, then posted with an HMAC-SHA256 signature and retried
  with exponential backoff until Tabs answers 2xx or attempts run out.
* Tabs side: the signature and timestamp are checked before anything is read,
  each event ID is recorded once so redelivery is a no-op, and status updates
  only move a pending operation forward, so a webhook and the synchronous
  provider response can arrive in either order.

The recovery worker still polls pending operations, so a lost webhook only
delays an outcome; it never loses one.
"""

import hashlib
import hmac
import json
import logging
import os
import random
import time
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from prometheus_client import Counter
from pydantic import BaseModel, Field, ValidationError

from .db import connect
from .ledger import queue_event

logger = logging.getLogger("tabs")
router = APIRouter(tags=["webhooks"])

SIGNATURE_HEADER = "Provider-Signature"
_warned = False
RECEIVED = Counter(
    "tabs_webhooks_received_total", "Provider webhooks received", ["outcome"]
)
DELIVERIES = Counter(
    "tabs_provider_webhook_deliveries_total",
    "Simulated provider webhook delivery attempts",
    ["outcome"],
)


def secret():
    value = os.getenv("PROVIDER_WEBHOOK_SECRET")
    if not value:
        raise RuntimeError("PROVIDER_WEBHOOK_SECRET is not set")
    return value.encode()


def sign(body: bytes, timestamp: int, key: bytes) -> str:
    digest = hmac.new(key, f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"t={timestamp},v1={digest.hexdigest()}"


def verify(body: bytes, header: str | None, key: bytes, now: float | None = None):
    """Raise ValueError unless the header signs this exact body recently."""
    if not header:
        raise ValueError("missing_signature")
    try:
        parts = dict(item.split("=", 1) for item in header.split(","))
        timestamp = int(parts["t"])
        received = parts["v1"]
    except (KeyError, ValueError) as error:
        raise ValueError("malformed_signature") from error
    tolerance = int(os.getenv("WEBHOOK_TOLERANCE_S", "300"))
    if abs((now or time.time()) - timestamp) > tolerance:
        raise ValueError("stale_signature")
    expected = sign(body, timestamp, key).split("v1=", 1)[1]
    if not hmac.compare_digest(expected, received):
        raise ValueError("invalid_signature")


# ---------------------------------------------------------------- provider side


def queue_webhook(conn, operation_id, kind, amount, reference, status):
    """Called inside the provider operation's transaction."""
    event_id = uuid4()
    event_type = f"{kind[:-1]}.{status}"  # charges -> charge.succeeded
    payload = {
        "id": str(event_id),
        "type": event_type,
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "data": {
            "operation_id": str(operation_id),
            "amount": amount,
            "reference": str(reference) if reference else None,
            "status": status,
        },
    }
    conn.execute(
        """INSERT INTO provider_webhook_deliveries(id,operation_id,event_type,payload)
        VALUES (%s,%s,%s,%s::jsonb)""",
        (event_id, operation_id, event_type, json.dumps(payload)),
    )


def backoff_seconds(attempts):
    base = float(os.getenv("WEBHOOK_BACKOFF_BASE_S", "1"))
    return min(base * 2 ** (attempts - 1), 300) * random.uniform(0.8, 1.2)


def deliver_due(client: httpx.Client | None = None, limit=10):
    """Post due webhooks once each. Returns how many rows were attempted."""
    url = os.getenv("PROVIDER_WEBHOOK_URL", "http://localhost:8000/webhooks/provider")
    max_attempts = int(os.getenv("WEBHOOK_MAX_ATTEMPTS", "6"))
    try:
        key = secret()
    except RuntimeError:
        global _warned
        if not _warned:
            logger.warning("webhook delivery disabled: PROVIDER_WEBHOOK_SECRET not set")
            _warned = True
        return 0
    owned = client is None
    client = client or httpx.Client(timeout=float(os.getenv("WEBHOOK_TIMEOUT_S", "2")))
    attempted = 0
    try:
        with connect() as conn:
            rows = conn.execute(
                """SELECT * FROM provider_webhook_deliveries
                WHERE status='pending' AND next_attempt_at <= now()
                ORDER BY next_attempt_at LIMIT %s FOR UPDATE SKIP LOCKED""",
                (limit,),
            ).fetchall()
            for row in rows:
                attempted += 1
                body = json.dumps(row["payload"], separators=(",", ":")).encode()
                headers = {
                    "Content-Type": "application/json",
                    SIGNATURE_HEADER: sign(body, int(time.time()), key),
                }
                try:
                    response = client.post(url, content=body, headers=headers)
                    error = (
                        None
                        if 200 <= response.status_code < 300
                        else f"http_{response.status_code}"
                    )
                except httpx.HTTPError as exc:
                    error = type(exc).__name__
                attempts = row["attempts"] + 1
                if error is None:
                    conn.execute(
                        """UPDATE provider_webhook_deliveries SET status='delivered',
                        attempts=%s,delivered_at=now(),last_error=NULL WHERE id=%s""",
                        (attempts, row["id"]),
                    )
                    DELIVERIES.labels("delivered").inc()
                elif attempts >= max_attempts:
                    conn.execute(
                        """UPDATE provider_webhook_deliveries SET status='failed',
                        attempts=%s,last_error=%s WHERE id=%s""",
                        (attempts, error, row["id"]),
                    )
                    DELIVERIES.labels("failed").inc()
                    logger.warning(
                        "webhook delivery gave up", extra={"trace_id": str(row["id"])}
                    )
                else:
                    conn.execute(
                        """UPDATE provider_webhook_deliveries SET attempts=%s,
                        last_error=%s,
                        next_attempt_at=now() + make_interval(secs => %s)
                        WHERE id=%s""",
                        (attempts, error, backoff_seconds(attempts), row["id"]),
                    )
                    DELIVERIES.labels("retry").inc()
    finally:
        if owned:
            client.close()
    return attempted


# -------------------------------------------------------------------- Tabs side


class EventData(BaseModel):
    operation_id: UUID
    amount: int = Field(ge=0, strict=True)
    reference: UUID | None = None
    status: Literal["succeeded", "declined"]


class Event(BaseModel):
    id: UUID
    type: Literal[
        "charge.succeeded", "charge.declined", "refund.succeeded", "refund.declined"
    ]
    created_at: datetime
    data: EventData


def reject(outcome, status_code, detail):
    RECEIVED.labels(outcome).inc()
    raise HTTPException(status_code, detail)


@router.post("/webhooks/provider")
async def receive(request: Request):
    body = await request.body()
    try:
        key = secret()
    except RuntimeError:
        reject("not_configured", 503, "webhook_secret_not_configured")
    try:
        verify(body, request.headers.get(SIGNATURE_HEADER), key)
    except ValueError as error:
        logger.warning("rejected provider webhook: " + str(error))
        reject("bad_signature", 401, str(error))
    try:
        event = Event.model_validate_json(body)
    except ValidationError:
        reject("invalid", 422, "invalid_event")
    # Database work is synchronous; keep it off the event loop.
    return await run_in_threadpool(apply_event, event)


def apply_event(event: Event):
    data = event.data

    def record(conn):
        return conn.execute(
            """INSERT INTO received_webhook_events(event_id,event_type,operation_id)
            VALUES (%s,%s,%s) ON CONFLICT DO NOTHING RETURNING event_id""",
            (event.id, event.type, data.operation_id),
        ).fetchone()

    return apply_outcome(
        "charge" if event.type.startswith("charge.") else "refund",
        data.operation_id,
        data.amount,
        data.status == "succeeded",
        record,
    )


def apply_outcome(kind, operation_id, amount, succeeded, record_event):
    """Apply one verified provider outcome. Shared by the simulated provider's
    webhook and the Stripe webhook.

    record_event(conn) stores the provider's event ID and returns a falsy value
    if it was already stored, which makes redelivery a no-op.
    """
    payment_to_finish = None
    with connect() as conn:
        if kind == "charge":
            row = conn.execute(
                "SELECT * FROM payments WHERE id=%s FOR UPDATE", (operation_id,)
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM refunds WHERE id=%s FOR UPDATE", (operation_id,)
            ).fetchone()
        # 404 is not recorded, so a webhook that overtakes our own commit is retried.
        if row is None:
            reject("unknown_operation", 404, "unknown_operation")
        if row["amount"] != amount:
            logger.warning(
                "webhook amount mismatch", extra={"payment_id": str(operation_id)}
            )
            reject("amount_mismatch", 409, "amount_mismatch")
        if not record_event(conn):
            RECEIVED.labels("duplicate").inc()
            return {"status": "duplicate"}
        if kind == "charge":
            new_state = "captured" if succeeded else "declined"
            moved = conn.execute(
                """UPDATE payments SET status=%s,last_error=NULL,updated_at=now()
                WHERE id=%s AND status='pending' RETURNING id""",
                (new_state, operation_id),
            ).fetchone()
            payment_to_finish = operation_id if moved else None
        else:
            moved = apply_refund_outcome(conn, row, succeeded, source="webhook")
    RECEIVED.labels("applied" if moved else "already_final").inc()
    if payment_to_finish:
        # Closing the bill takes the same session lock as the API and recovery
        # worker, so only one of them finalizes. If another holds it, it finishes.
        from .payments import advance_payment

        advance_payment(payment_to_finish)
    return {"status": "applied" if moved else "already_final"}


def apply_refund_outcome(conn, refund, succeeded, source):
    """Move a pending refund to its final state exactly once.

    Used by both the synchronous provider response and the webhook, so only the
    first of them changes the row and queues PaymentRefunded.
    """
    moved = conn.execute(
        """UPDATE refunds SET status=%s,last_error=NULL,updated_at=now()
        WHERE id=%s AND status='pending' RETURNING id""",
        ("succeeded" if succeeded else "failed", refund["id"]),
    ).fetchone()
    if moved and succeeded:
        queue_event(
            conn,
            "PaymentRefunded",
            {
                "refund_id": str(refund["id"]),
                "payment_id": str(refund["payment_id"]),
                "amount": refund["amount"],
                "currency": "EUR",
                "reason": refund["reason"],
            },
            refund["payment_id"],
        )
    if moved:
        logger.info(
            "refund outcome applied by " + source,
            extra={"refund_id": str(refund["id"])},
        )
    return bool(moved)
