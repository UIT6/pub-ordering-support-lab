"""Provider webhook tests against a disposable PostgreSQL database.

These need no Docker, RabbitMQ or Ordering service. Point the libpq variables at
an EMPTY database you can throw away; every test truncates the Tabs tables.

    createdb tabs_webhook_test
    cd services/tabs
    RUN_TABS_WEBHOOK_TESTS=1 PGHOST=localhost PGDATABASE=tabs_webhook_test \\
        python -m unittest tests.test_webhooks -v
"""

import json
import os
import time
import unittest
import uuid
from pathlib import Path

import httpx

ENABLED = os.getenv("RUN_TABS_WEBHOOK_TESTS") == "1"
SECRET = "test-webhook-secret"
MIGRATIONS = Path(__file__).resolve().parents[1] / "migrations"

if ENABLED:
    os.environ["PROVIDER_WEBHOOK_SECRET"] = SECRET
    os.environ["PROVIDER_WEBHOOK_URL"] = "http://testserver/webhooks/provider"
    os.environ["WEBHOOK_BACKOFF_BASE_S"] = "60"
    from fastapi.testclient import TestClient

    from app.db import connect
    from app.main import app
    from app.webhooks import apply_refund_outcome, deliver_due, sign


def query(statement, params=None):
    with connect() as conn:
        return conn.execute(statement, params).fetchall()


@unittest.skipUnless(
    ENABLED, "set RUN_TABS_WEBHOOK_TESTS=1 and a disposable PGDATABASE"
)
class ProviderWebhooks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with connect() as conn:
            exists = conn.execute("SELECT to_regclass('tabs') AS t").fetchone()["t"]
            if exists is None:
                for migration in sorted(MIGRATIONS.glob("[0-9]*.sql")):
                    conn.execute(migration.read_text())
        cls.client = TestClient(app)

    def setUp(self):
        os.environ["WEBHOOK_MAX_ATTEMPTS"] = "6"
        with connect() as conn:
            conn.execute(
                """TRUNCATE provider_webhook_deliveries, received_webhook_events,
                provider_operations, refunds, payments, tab_orders, tabs, outbox"""
            )

    # ------------------------------------------------------------ fixtures

    def pending_payment(self, table="38", amount=600, status="pending"):
        tab, payment, order = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        snapshot = {
            "table_id": table,
            "orders": [{"order_id": str(order), "total": amount}],
        }
        with connect() as conn:
            conn.execute(
                "INSERT INTO tabs(id,table_id,status) VALUES (%s,%s,'settling')",
                (tab, table),
            )
            conn.execute(
                """INSERT INTO tab_orders(order_id,tab_id,table_id,amount,placed_at)
                VALUES (%s,%s,%s,%s,now())""",
                (order, tab, table, amount),
            )
            conn.execute(
                """INSERT INTO payments(id,tab_id,idempotency_key,status,amount,snapshot)
                VALUES (%s,%s,%s,%s,%s,%s::jsonb)""",
                (payment, tab, uuid.uuid4(), status, amount, json.dumps(snapshot)),
            )
        return tab, payment

    def pending_refund(self, amount=200):
        _, payment = self.pending_payment(status="succeeded")
        refund = uuid.uuid4()
        with connect() as conn:
            conn.execute(
                """INSERT INTO refunds(id,payment_id,idempotency_key,amount,reason,status)
                VALUES (%s,%s,%s,%s,'Staff adjustment','pending')""",
                (refund, payment, uuid.uuid4(), amount),
            )
        return payment, refund

    def event(
        self, operation, kind="charge", status="succeeded", amount=600, event_id=None
    ):
        return {
            "id": str(event_id or uuid.uuid4()),
            "type": f"{kind}.{status}",
            "created_at": "2026-12-09T12:00:00Z",
            "data": {
                "operation_id": str(operation),
                "amount": amount,
                "status": status,
            },
        }

    def post(self, event, key=SECRET, timestamp=None):
        body = json.dumps(event).encode()
        header = sign(body, timestamp or int(time.time()), key.encode())
        return self.client.post(
            "/webhooks/provider",
            content=body,
            headers={"Provider-Signature": header, "Content-Type": "application/json"},
        )

    def status(self, table, row_id):
        return query(f"SELECT status FROM {table} WHERE id=%s", (row_id,))[0]["status"]

    def outbox(self, event_type):
        return query(
            "SELECT count(*) AS n FROM outbox WHERE event_type=%s", (event_type,)
        )[0]["n"]

    # --------------------------------------------------------- receiver side

    def test_signed_charge_webhook_settles_bill_once(self):
        tab, payment = self.pending_payment()
        response = self.post(self.event(payment))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "applied")
        self.assertEqual(self.status("payments", payment), "succeeded")
        self.assertEqual(self.status("tabs", tab), "settled")
        self.assertEqual(self.outbox("TabSettled"), 1)

    def test_redelivered_event_is_a_noop(self):
        _, payment = self.pending_payment()
        event = self.event(payment)
        self.assertEqual(self.post(event).json()["status"], "applied")
        again = self.post(event)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["status"], "duplicate")
        self.assertEqual(self.outbox("TabSettled"), 1)

    def test_declined_charge_reopens_bill(self):
        tab, payment = self.pending_payment()
        self.post(self.event(payment, status="declined"))
        self.assertEqual(self.status("payments", payment), "failed")
        self.assertEqual(self.status("tabs", tab), "open")
        self.assertEqual(self.outbox("PaymentFailed"), 1)

    def test_wrong_key_is_rejected_and_not_recorded(self):
        _, payment = self.pending_payment()
        response = self.post(self.event(payment), key="attacker-key")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"], "invalid_signature")
        self.assertEqual(self.status("payments", payment), "pending")
        self.assertEqual(
            query("SELECT count(*) AS n FROM received_webhook_events")[0]["n"], 0
        )

    def test_tampered_body_is_rejected(self):
        _, payment = self.pending_payment()
        event = self.event(payment)
        header = sign(json.dumps(event).encode(), int(time.time()), SECRET.encode())
        event["data"]["amount"] = 1
        response = self.client.post(
            "/webhooks/provider",
            content=json.dumps(event).encode(),
            headers={"Provider-Signature": header},
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.status("payments", payment), "pending")

    def test_replayed_old_signature_is_rejected(self):
        _, payment = self.pending_payment()
        response = self.post(self.event(payment), timestamp=int(time.time()) - 3600)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"], "stale_signature")

    def test_missing_signature_is_rejected(self):
        _, payment = self.pending_payment()
        response = self.client.post("/webhooks/provider", json=self.event(payment))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["detail"], "missing_signature")

    def test_unknown_operation_is_retryable(self):
        response = self.post(self.event(uuid.uuid4()))
        self.assertEqual(response.status_code, 404)
        # Not recorded, so a redelivery after our own commit is still applied.
        self.assertEqual(
            query("SELECT count(*) AS n FROM received_webhook_events")[0]["n"], 0
        )

    def test_amount_mismatch_is_refused(self):
        _, payment = self.pending_payment(amount=600)
        response = self.post(self.event(payment, amount=900))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.status("payments", payment), "pending")

    def test_webhook_after_synchronous_response_changes_nothing(self):
        _, payment = self.pending_payment(status="succeeded")
        response = self.post(self.event(payment))
        self.assertEqual(response.json()["status"], "already_final")
        self.assertEqual(self.outbox("TabSettled"), 0)

    def test_refund_webhook_and_response_emit_one_event(self):
        _, refund = self.pending_refund(amount=200)
        response = self.post(self.event(refund, kind="refund", amount=200))
        self.assertEqual(response.json()["status"], "applied")
        # The synchronous provider response arrives second and must not repeat it.
        with connect() as conn:
            row = conn.execute(
                "SELECT * FROM refunds WHERE id=%s", (refund,)
            ).fetchone()
            self.assertFalse(
                apply_refund_outcome(conn, row, True, source="provider response")
            )
        self.assertEqual(self.status("refunds", refund), "succeeded")
        self.assertEqual(self.outbox("PaymentRefunded"), 1)

    # --------------------------------------------------------- provider side

    def test_provider_operation_queues_and_delivers_signed_webhook(self):
        tab, payment = self.pending_payment()
        receipt = self.client.post(
            "/simulated-provider/charges", json={"id": str(payment), "amount": 600}
        )
        self.assertEqual(receipt.json()["status"], "succeeded")
        # A replayed provider call does not queue a second webhook.
        self.client.post(
            "/simulated-provider/charges", json={"id": str(payment), "amount": 600}
        )
        self.assertEqual(
            query("SELECT count(*) AS n FROM provider_webhook_deliveries")[0]["n"], 1
        )

        self.assertEqual(deliver_due(client=self.client), 1)
        delivery = query("SELECT * FROM provider_webhook_deliveries")[0]
        self.assertEqual((delivery["status"], delivery["attempts"]), ("delivered", 1))
        self.assertEqual(self.status("payments", payment), "succeeded")
        self.assertEqual(self.status("tabs", tab), "settled")

    def test_failed_delivery_backs_off_then_gives_up(self):
        _, payment = self.pending_payment()
        self.client.post(
            "/simulated-provider/charges", json={"id": str(payment), "amount": 600}
        )
        os.environ["WEBHOOK_MAX_ATTEMPTS"] = "2"
        down = httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(503))
        )

        self.assertEqual(deliver_due(client=down), 1)
        row = query(
            "SELECT *, next_attempt_at > now() + interval '30 seconds' AS later FROM provider_webhook_deliveries"
        )[0]
        self.assertEqual(
            (row["status"], row["attempts"], row["last_error"]),
            ("pending", 1, "http_503"),
        )
        self.assertTrue(row["later"], "retry must wait for the backoff")
        self.assertEqual(deliver_due(client=down), 0, "not due yet")

        query(
            "UPDATE provider_webhook_deliveries SET next_attempt_at=now() RETURNING id"
        )
        deliver_due(client=down)
        row = query("SELECT * FROM provider_webhook_deliveries")[0]
        self.assertEqual((row["status"], row["attempts"]), ("failed", 2))
        # The recovery worker, not the webhook, still owns this payment's outcome.
        self.assertEqual(self.status("payments", payment), "pending")

    def test_network_error_is_retried(self):
        _, payment = self.pending_payment()
        self.client.post(
            "/simulated-provider/charges", json={"id": str(payment), "amount": 600}
        )

        def refuse(request):
            raise httpx.ConnectError("connection refused", request=request)

        deliver_due(client=httpx.Client(transport=httpx.MockTransport(refuse)))
        row = query("SELECT * FROM provider_webhook_deliveries")[0]
        self.assertEqual(
            (row["status"], row["last_error"]), ("pending", "ConnectError")
        )
        query(
            "UPDATE provider_webhook_deliveries SET next_attempt_at=now() RETURNING id"
        )
        deliver_due(client=self.client)
        self.assertEqual(
            query("SELECT status FROM provider_webhook_deliveries")[0]["status"],
            "delivered",
        )


if __name__ == "__main__":
    unittest.main()
