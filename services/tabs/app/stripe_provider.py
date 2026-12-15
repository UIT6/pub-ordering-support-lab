"""Stripe test-mode payment provider (PAYMENT_PROVIDER=stripe).

Charges use PaymentIntents and refunds use the Refunds API. Outcomes reach Tabs
two ways, like the simulated provider: the synchronous API response, and a
webhook verified with Stripe's own signature check (stripe.Webhook.construct_event).
Either can arrive first. Both go through the same "only a pending operation moves
forward" updates, and each Stripe event ID is recorded once.

Safety:
* Only test-mode keys (sk_test_ / rk_test_) are accepted, and live-mode events
  are rejected, so this code cannot move real money.
* Every create call sends an idempotency key derived from the local payment or
  refund ID, so a retry after a timeout returns the original Stripe object
  instead of charging twice. The Stripe object ID is also stored locally
  (provider_ref) and later retries read that object directly.
* Card details never touch this service: the demo pays with Stripe's test
  PaymentMethods (pm_card_visa, pm_card_chargeDeclined).
"""

import logging
import os
from uuid import UUID

import stripe
from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from .db import connect
from .gateway import CALLS, Rejected, Unavailable, provider_breaker
from .webhooks import RECEIVED, apply_outcome

logger = logging.getLogger("tabs")
router = APIRouter(tags=["stripe"])

MIN_CHARGE_CENTS = 50  # Stripe's minimum for EUR
TEST_METHODS = {"success": "pm_card_visa", "decline": "pm_card_chargeDeclined"}

stripe.max_network_retries = int(os.getenv("STRIPE_NETWORK_RETRIES", "2"))
stripe.default_http_client = stripe.HTTPXClient(
    timeout=float(os.getenv("STRIPE_TIMEOUT_S", "10")), allow_sync_methods=True
)


def enabled():
    return os.getenv("PAYMENT_PROVIDER", "simulated") == "stripe"


def api_key():
    key = os.getenv("STRIPE_SECRET_KEY", "")
    if not key.startswith(("sk_test_", "rk_test_")):
        # Refuse missing and live keys alike.
        raise Rejected("stripe_test_key_required")
    return key


def _guarded(operation):
    """Run one Stripe API call behind the shared provider circuit breaker."""
    if not provider_breaker.allow():
        CALLS.labels("stripe", "circuit_open").inc()
        raise Unavailable("provider_circuit_open")
    try:
        result = operation()
    except stripe.CardError:
        # A decline is a normal answer from a healthy provider.
        provider_breaker.record_success()
        CALLS.labels("stripe", "declined").inc()
        raise
    except (stripe.APIConnectionError, stripe.RateLimitError, stripe.APIError) as error:
        provider_breaker.record_failure()
        CALLS.labels("stripe", "unavailable").inc()
        raise Unavailable(f"stripe_{type(error).__name__}") from error
    except stripe.StripeError as error:
        # Bad request, auth, idempotency conflict: retrying will not help.
        provider_breaker.record_success()
        CALLS.labels("stripe", "rejected").inc()
        raise Rejected(f"stripe_{getattr(error, 'code', None) or type(error).__name__}") from error
    provider_breaker.record_success()
    CALLS.labels("stripe", "success").inc()
    return result


def _save_ref(table, row_id, ref):
    with connect() as conn:
        conn.execute(
            f"UPDATE {table} SET provider_ref=%s WHERE id=%s AND provider_ref IS NULL",
            (ref, row_id),
        )


def charge(payment):
    """Capture a bill. Returns {"status": "succeeded" | "declined"}."""
    key = api_key()
    amount = payment["amount"]
    if amount == 0:
        return {"status": "succeeded"}  # every order was cancelled; nothing to charge
    if amount < MIN_CHARGE_CENTS:
        raise Rejected("amount_below_stripe_minimum")
    if payment.get("provider_ref"):
        intent = _guarded(
            lambda: stripe.PaymentIntent.retrieve(payment["provider_ref"], api_key=key)
        )
    else:
        try:
            intent = _guarded(
                lambda: stripe.PaymentIntent.create(
                    amount=amount,
                    currency="eur",
                    payment_method=TEST_METHODS.get(payment.get("simulate"), "pm_card_visa"),
                    payment_method_types=["card"],
                    confirm=True,
                    description=f"Pub tab {payment['tab_id']}",
                    metadata={
                        "payment_id": str(payment["id"]),
                        "tab_id": str(payment["tab_id"]),
                    },
                    idempotency_key=f"tabs-charge-{payment['id']}",
                    api_key=key,
                )
            )
        except stripe.CardError as error:
            declined = (error.error and error.error.payment_intent) or {}
            if declined.get("id"):
                _save_ref("payments", payment["id"], declined["id"])
            logger.info("stripe declined the charge", extra={"payment_id": str(payment["id"])})
            return {"status": "declined"}
        _save_ref("payments", payment["id"], intent["id"])
    if intent["amount"] != amount:
        raise Rejected("stripe_amount_mismatch")
    if intent["status"] == "succeeded":
        return {"status": "succeeded"}
    if intent["status"] in ("requires_payment_method", "canceled"):
        return {"status": "declined"}
    # processing / requires_action: leave pending for the webhook or recovery worker.
    raise Unavailable(f"stripe_payment_{intent['status']}")


def refund(refund_row):
    """Refund part or all of a captured payment. Returns {"status": ...}."""
    key = api_key()
    with connect() as conn:
        payment = conn.execute(
            "SELECT provider_ref FROM payments WHERE id=%s", (refund_row["payment_id"],)
        ).fetchone()
    if not payment or not payment["provider_ref"]:
        raise Rejected("payment_not_charged_through_stripe")
    if refund_row.get("provider_ref"):
        result = _guarded(
            lambda: stripe.Refund.retrieve(refund_row["provider_ref"], api_key=key)
        )
    else:
        result = _guarded(
            lambda: stripe.Refund.create(
                payment_intent=payment["provider_ref"],
                amount=refund_row["amount"],
                metadata={
                    "refund_id": str(refund_row["id"]),
                    "payment_id": str(refund_row["payment_id"]),
                },
                idempotency_key=f"tabs-refund-{refund_row['id']}",
                api_key=key,
            )
        )
        _save_ref("refunds", refund_row["id"], result["id"])
    if result["status"] == "succeeded":
        return {"status": "succeeded"}
    if result["status"] in ("failed", "canceled"):
        return {"status": "declined"}
    raise Unavailable(f"stripe_refund_{result['status']}")


# ------------------------------------------------------------------ webhooks

CHARGE_EVENTS = {
    "payment_intent.succeeded": True,
    "payment_intent.payment_failed": False,
}
REFUND_EVENTS = {"refund.created", "refund.updated", "refund.failed"}


def ignore(reason):
    RECEIVED.labels("ignored").inc()
    return {"status": "ignored", "reason": reason}


@router.post("/webhooks/stripe")
async def receive_stripe(request: Request):
    body = await request.body()
    secret = os.getenv("STRIPE_WEBHOOK_SECRET")
    if not secret:
        RECEIVED.labels("not_configured").inc()
        raise HTTPException(503, "stripe_webhook_secret_not_configured")
    try:
        event = stripe.Webhook.construct_event(
            body,
            request.headers.get("Stripe-Signature", ""),
            secret,
            tolerance=int(os.getenv("WEBHOOK_TOLERANCE_S", "300")),
        )
    except stripe.SignatureVerificationError as error:
        logger.warning("rejected stripe webhook: bad signature")
        RECEIVED.labels("bad_signature").inc()
        raise HTTPException(401, "invalid_signature") from error
    except ValueError as error:
        RECEIVED.labels("invalid").inc()
        raise HTTPException(400, "invalid_payload") from error
    if event.get("livemode"):
        RECEIVED.labels("live_mode").inc()
        raise HTTPException(400, "live_mode_events_not_accepted")
    return await run_in_threadpool(apply_stripe_event, event)


def apply_stripe_event(event):
    obj = event["data"]["object"]
    metadata = obj.get("metadata") or {}
    if event["type"] in CHARGE_EVENTS:
        kind, field, succeeded = "charge", "payment_id", CHARGE_EVENTS[event["type"]]
    elif event["type"] in REFUND_EVENTS:
        if obj.get("status") == "succeeded":
            succeeded = True
        elif obj.get("status") in ("failed", "canceled"):
            succeeded = False
        else:
            return ignore("refund_not_final")
        kind, field = "refund", "refund_id"
    else:
        return ignore("unhandled_type")
    try:
        operation_id = UUID(metadata.get(field, ""))
    except ValueError:
        # Not one of ours, e.g. a `stripe trigger` test event.
        return ignore("no_tabs_metadata")

    def record(conn):
        return conn.execute(
            """INSERT INTO stripe_webhook_events(event_id,event_type,operation_id)
            VALUES (%s,%s,%s) ON CONFLICT DO NOTHING RETURNING event_id""",
            (event["id"], event["type"], operation_id),
        ).fetchone()

    return apply_outcome(kind, operation_id, obj["amount"], succeeded, record)
