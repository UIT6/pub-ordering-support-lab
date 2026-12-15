"""Stripe test-mode provider tests against a disposable PostgreSQL database.

Stripe's HTTP API is replaced with fakes, so these run offline and need no Stripe
account. Webhook signatures are real: each test event is signed the way Stripe
signs it and checked by stripe.Webhook.construct_event.

    createdb tabs_webhook_test
    cd services/tabs
    RUN_TABS_WEBHOOK_TESTS=1 PGHOST=localhost PGDATABASE=tabs_webhook_test \\
        python -m unittest tests.test_stripe -v
"""

import hashlib
import hmac
import json
import os
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

ENABLED = os.getenv("RUN_TABS_WEBHOOK_TESTS") == "1"
WHSEC = "whsec_test_secret"
MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"

if ENABLED:
    import stripe
    from fastapi.testclient import TestClient

    from app.breaker import CircuitBreaker
    from app.db import connect
    from app.main import app
    from app.payments import advance_payment, advance_refund


def query(statement, params=None):
    with connect() as conn:
        return conn.execute(statement, params).fetchall()


def intent(pi_id, amount, status="succeeded"):
    return {"id": pi_id, "object": "payment_intent", "amount": amount, "status": status}


def card_error(pi_id, amount):
    return stripe.CardError(
        "Your card was declined.",
        None,
        "card_declined",
        http_status=402,
        json_body={
            "error": {
                "type": "card_error",
                "code": "card_declined",
                "message": "Your card was declined.",
                "payment_intent": intent(pi_id, amount, "requires_payment_method"),
            }
        },
    )


@unittest.skipUnless(
    ENABLED, "set RUN_TABS_WEBHOOK_TESTS=1 and a disposable PGDATABASE"
)
class StripeProvider(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with connect() as conn:
            if conn.execute("SELECT to_regclass('tabs') AS t").fetchone()["t"] is None:
                for migration in sorted(MIGRATIONS.glob("[0-9]*.sql")):
                    conn.execute(migration.read_text())
            elif (
                conn.execute(
                    "SELECT to_regclass('stripe_webhook_events') AS t"
                ).fetchone()["t"]
                is None
            ):
                conn.execute((MIGRATIONS / "0004_stripe_provider.sql").read_text())
        cls.client = TestClient(app)

    def setUp(self):
        self.env = mock.patch.dict(
            os.environ,
            {
                "PAYMENT_PROVIDER": "stripe",
                "STRIPE_SECRET_KEY": "sk_test_fake",
                "STRIPE_WEBHOOK_SECRET": WHSEC,
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        # A fresh breaker per test, so failures in one test don't leak.
        breaker = CircuitBreaker(5, 10, 10)
        for module in ("app.gateway", "app.stripe_provider"):
            patcher = mock.patch(f"{module}.provider_breaker", breaker)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.create_pi = self.patch("stripe.PaymentIntent.create")
        self.retrieve_pi = self.patch("stripe.PaymentIntent.retrieve")
        self.create_refund = self.patch("stripe.Refund.create")
        self.retrieve_refund = self.patch("stripe.Refund.retrieve")
        with connect() as conn:
            conn.execute(
                """TRUNCATE stripe_webhook_events, provider_webhook_deliveries,
                received_webhook_events, provider_operations, refunds, payments,
                tab_orders, tabs, outbox"""
            )

    def patch(self, target):
        patcher = mock.patch(target)
        fake = patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    # ------------------------------------------------------------ fixtures

    def pending_payment(self, amount=600, status="pending", provider_ref=None):
        tab, payment, order = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        snapshot = {"table_id": "7", "orders": [{"order_id": str(order), "total": amount}]}
        with connect() as conn:
            conn.execute(
                "INSERT INTO tabs(id,table_id,status) VALUES (%s,'7','settling')",
                (tab,),
            )
            conn.execute(
                """INSERT INTO tab_orders(order_id,tab_id,table_id,amount,placed_at)
                VALUES (%s,%s,'7',%s,now())""",
                (order, tab, amount),
            )
            conn.execute(
                """INSERT INTO payments(id,tab_id,idempotency_key,status,amount,snapshot,provider_ref)
                VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s)""",
                (payment, tab, uuid.uuid4(), status, amount, json.dumps(snapshot), provider_ref),
            )
        return tab, payment

    def pending_refund(self, amount=200):
        _, payment = self.pending_payment(status="succeeded", provider_ref="pi_paid")
        refund = uuid.uuid4()
        with connect() as conn:
            conn.execute(
                """INSERT INTO refunds(id,payment_id,idempotency_key,amount,reason,status)
                VALUES (%s,%s,%s,%s,'Staff adjustment','pending')""",
                (refund, payment, uuid.uuid4(), amount),
            )
        return payment, refund

    def row(self, table, row_id):
        return query(f"SELECT * FROM {table} WHERE id=%s", (row_id,))[0]

    def outbox(self, event_type):
        return query(
            "SELECT count(*) AS n FROM outbox WHERE event_type=%s", (event_type,)
        )[0]["n"]

    def event(self, event_type, obj, event_id=None, livemode=False):
        return {
            "id": event_id or f"evt_{uuid.uuid4().hex}",
            "object": "event",
            "type": event_type,
            "livemode": livemode,
            "created": int(time.time()),
            "data": {"object": obj},
        }

    def post(self, event, secret=WHSEC, timestamp=None):
        payload = json.dumps(event)
        timestamp = timestamp or int(time.time())
        signature = hmac.new(
            secret.encode(), f"{timestamp}.{payload}".encode(), hashlib.sha256
        ).hexdigest()
        return self.client.post(
            "/webhooks/stripe",
            content=payload,
            headers={
                "Stripe-Signature": f"t={timestamp},v1={signature}",
                "Content-Type": "application/json",
            },
        )

    def paid_event(self, payment, amount=600, event_type="payment_intent.succeeded"):
        obj = intent("pi_hook", amount)
        obj["metadata"] = {"payment_id": str(payment)}
        return self.event(event_type, obj)

    # -------------------------------------------------------------- charges

    def test_charge_uses_payment_intent_with_idempotency_key(self):
        tab, payment = self.pending_payment()
        self.create_pi.return_value = intent("pi_1", 600)
        advance_payment(payment)
        kwargs = self.create_pi.call_args.kwargs
        self.assertEqual(kwargs["idempotency_key"], f"tabs-charge-{payment}")
        self.assertEqual((kwargs["amount"], kwargs["currency"]), (600, "eur"))
        self.assertEqual(kwargs["payment_method"], "pm_card_visa")
        self.assertTrue(kwargs["confirm"])
        self.assertEqual(kwargs["metadata"]["payment_id"], str(payment))
        self.assertEqual(self.row("payments", payment)["status"], "succeeded")
        self.assertEqual(self.row("payments", payment)["provider_ref"], "pi_1")
        self.assertEqual(self.row("tabs", tab)["status"], "settled")
        self.assertEqual(self.outbox("TabSettled"), 1)

    def test_card_decline_fails_payment_and_reopens_tab(self):
        tab, payment = self.pending_payment()
        self.create_pi.side_effect = card_error("pi_declined", 600)
        advance_payment(payment)
        self.assertEqual(self.row("payments", payment)["status"], "failed")
        self.assertEqual(self.row("payments", payment)["provider_ref"], "pi_declined")
        self.assertEqual(self.row("tabs", tab)["status"], "open")
        self.assertEqual(self.outbox("PaymentFailed"), 1)

    def test_network_error_retries_with_the_same_idempotency_key(self):
        _, payment = self.pending_payment()
        self.create_pi.side_effect = [
            stripe.APIConnectionError("connection reset"),
            intent("pi_2", 600),
        ]
        advance_payment(payment)
        self.assertEqual(self.row("payments", payment)["status"], "pending")
        self.assertIn("APIConnectionError", self.row("payments", payment)["last_error"])
        advance_payment(payment)  # what the recovery worker does
        keys = {c.kwargs["idempotency_key"] for c in self.create_pi.call_args_list}
        self.assertEqual(keys, {f"tabs-charge-{payment}"})
        self.assertEqual(self.row("payments", payment)["status"], "succeeded")
        self.assertEqual(self.outbox("TabSettled"), 1)

    def test_stored_payment_intent_is_read_not_recreated(self):
        _, payment = self.pending_payment(provider_ref="pi_known")
        self.retrieve_pi.return_value = intent("pi_known", 600)
        advance_payment(payment)
        self.create_pi.assert_not_called()
        self.assertEqual(self.retrieve_pi.call_args.args[0], "pi_known")
        self.assertEqual(self.row("payments", payment)["status"], "succeeded")

    def test_live_key_is_refused(self):
        _, payment = self.pending_payment()
        os.environ["STRIPE_SECRET_KEY"] = "sk_live_real_money"
        advance_payment(payment)
        self.create_pi.assert_not_called()
        self.assertEqual(self.row("payments", payment)["status"], "pending")
        self.assertEqual(
            self.row("payments", payment)["last_error"], "stripe_test_key_required"
        )

    def test_webhook_first_then_api_response_settles_once(self):
        tab, payment = self.pending_payment()
        response = self.post(self.paid_event(payment))
        self.assertEqual(response.json()["status"], "applied", response.text)
        self.create_pi.return_value = intent("pi_3", 600)
        advance_payment(payment)  # late synchronous path finds nothing to do
        self.assertEqual(self.row("tabs", tab)["status"], "settled")
        self.assertEqual(self.outbox("TabSettled"), 1)

    # -------------------------------------------------------------- refunds

    def test_pending_refund_is_finished_once_by_webhook(self):
        _, refund = self.pending_refund()
        self.create_refund.return_value = {"id": "re_1", "amount": 200, "status": "pending"}
        advance_refund(refund)
        self.assertEqual(self.create_refund.call_args.kwargs["payment_intent"], "pi_paid")
        self.assertEqual(
            self.create_refund.call_args.kwargs["idempotency_key"], f"tabs-refund-{refund}"
        )
        self.assertEqual(self.row("refunds", refund)["status"], "pending")
        self.assertEqual(self.row("refunds", refund)["provider_ref"], "re_1")

        obj = {"id": "re_1", "object": "refund", "amount": 200, "status": "succeeded",
               "metadata": {"refund_id": str(refund)}}
        event = self.event("refund.updated", obj)
        self.assertEqual(self.post(event).json()["status"], "applied")
        self.assertEqual(self.post(event).json()["status"], "duplicate")
        self.assertEqual(self.row("refunds", refund)["status"], "succeeded")

        self.retrieve_refund.return_value = {"id": "re_1", "amount": 200, "status": "succeeded"}
        advance_refund(refund)  # already final: no second event
        self.create_refund.assert_called_once()
        self.assertEqual(self.outbox("PaymentRefunded"), 1)

    def test_refund_of_unknown_stripe_payment_is_rejected(self):
        _, payment = self.pending_payment(status="succeeded")  # no provider_ref
        refund = uuid.uuid4()
        with connect() as conn:
            conn.execute(
                """INSERT INTO refunds(id,payment_id,idempotency_key,amount,reason,status)
                VALUES (%s,%s,%s,100,'x','pending')""",
                (refund, payment, uuid.uuid4()),
            )
        advance_refund(refund)
        self.create_refund.assert_not_called()
        self.assertEqual(self.row("refunds", refund)["status"], "failed")

    # ------------------------------------------------------------- webhooks

    def test_signed_payment_webhook_settles_and_dedupes(self):
        tab, payment = self.pending_payment()
        event = self.paid_event(payment)
        self.assertEqual(self.post(event).json()["status"], "applied")
        self.assertEqual(self.post(event).json()["status"], "duplicate")
        self.assertEqual(self.row("tabs", tab)["status"], "settled")
        self.assertEqual(self.outbox("TabSettled"), 1)

    def test_bad_or_stale_signature_is_rejected_before_any_change(self):
        _, payment = self.pending_payment()
        event = self.paid_event(payment)
        self.assertEqual(self.post(event, secret="whsec_wrong").status_code, 401)
        stale = int(time.time()) - 3600
        self.assertEqual(self.post(event, timestamp=stale).status_code, 401)
        self.assertEqual(self.row("payments", payment)["status"], "pending")

    def test_amount_mismatch_is_rejected(self):
        _, payment = self.pending_payment()
        response = self.post(self.paid_event(payment, amount=1))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.row("payments", payment)["status"], "pending")

    def test_live_mode_event_is_rejected(self):
        _, payment = self.pending_payment()
        obj = intent("pi_live", 600)
        obj["metadata"] = {"payment_id": str(payment)}
        response = self.post(self.event("payment_intent.succeeded", obj, livemode=True))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.row("payments", payment)["status"], "pending")

    def test_event_without_tabs_metadata_is_ignored(self):
        response = self.post(self.event("payment_intent.succeeded", intent("pi_x", 500)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ignored")

    def test_failed_payment_webhook_declines(self):
        tab, payment = self.pending_payment()
        response = self.post(
            self.paid_event(payment, event_type="payment_intent.payment_failed")
        )
        self.assertEqual(response.json()["status"], "applied")
        self.assertEqual(self.row("payments", payment)["status"], "failed")
        self.assertEqual(self.row("tabs", tab)["status"], "open")


if __name__ == "__main__":
    unittest.main()
