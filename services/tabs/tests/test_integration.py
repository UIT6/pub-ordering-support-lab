"""Opt-in integration tests against pub-1; reserve empty table 38 for the run.

Run from the repository root after starting Ordering, Tabs and its worker:
RUN_TABS_INTEGRATION=1 python3 -m unittest discover -s services/tabs/tests -v
Only synthetic fixtures on table 38 are created and removed. No Inventory or
Fulfilment service is required: fixtures model orders already handled by them.
"""

import concurrent.futures
import json
import os
import subprocess
import time
import unittest
import urllib.error
import urllib.request
import uuid


def sql(database, statement):
    result = subprocess.run(
        [
            "docker",
            "compose",
            "exec",
            "-T",
            "-e",
            f"TEST_DB={database}",
            "postgres-pub1",
            "sh",
            "-c",
            'exec psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$TEST_DB"',
        ],
        input=statement,
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


def api(method, path, body=None, key=None, port=8104):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Idempotency-Key"] = str(key)
    request = urllib.request.Request(
        f"http://localhost:{port}" + path,
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        with error:
            return error.code, json.load(error)


def wait_for(read, predicate, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = read()
        if predicate(result):
            return result
        time.sleep(0.2)
    raise AssertionError(f"timed out; last result {result}")


@unittest.skipUnless(
    os.getenv("RUN_TABS_INTEGRATION") == "1", "opt-in Docker integration test"
)
class PaymentsIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        def ready():
            try:
                return (
                    api("GET", "/ready")[0] == 200
                    and api("GET", "/ready", port=8101)[0] == 200
                )
            except (urllib.error.URLError, ConnectionError):
                return False

        wait_for(ready, bool, timeout=40)

    def setUp(self):
        self.assertEqual(
            sql("tabs", "SELECT count(*) FROM tabs WHERE table_id='38'"),
            "0",
            "table 38 must be empty; never clear someone else's data",
        )
        self.assertEqual(
            sql("pub1", "SELECT count(*) FROM ordering.orders WHERE table_id='38'"), "0"
        )
        self.tab = api("POST", "/tabs", {"table_id": "38"})[1]["id"]

    def tearDown(self):
        messages = json.loads(
            sql(
                "pub1",
                "SELECT COALESCE(json_agg(id),'[]') FROM ordering.outbox WHERE payload->>'table_id'='38'",
            )
        )
        if messages:
            ids = ",".join("'" + str(uuid.UUID(value)) + "'" for value in messages)
            wait_for(
                lambda: sql(
                    "tabs",
                    f"SELECT count(*) FROM processed_messages WHERE message_id IN ({ids})",
                ),
                lambda n: int(n) == len(messages),
            )
        sql(
            "tabs",
            """
            DELETE FROM provider_operations WHERE id IN
                (SELECT r.id FROM refunds r JOIN payments p ON p.id=r.payment_id JOIN tabs t ON t.id=p.tab_id WHERE t.table_id='38')
                OR id IN (SELECT p.id FROM payments p JOIN tabs t ON t.id=p.tab_id WHERE t.table_id='38');
            DELETE FROM refunds WHERE payment_id IN (SELECT p.id FROM payments p JOIN tabs t ON t.id=p.tab_id WHERE t.table_id='38');
            DELETE FROM outbox WHERE correlation_id IN (SELECT id FROM tabs WHERE table_id='38')
                OR correlation_id IN (SELECT p.id FROM payments p JOIN tabs t ON t.id=p.tab_id WHERE t.table_id='38');
            DELETE FROM payments WHERE tab_id IN (SELECT id FROM tabs WHERE table_id='38');
            DELETE FROM tab_orders WHERE table_id='38';
            DELETE FROM tabs WHERE table_id='38';
        """,
        )
        sql(
            "pub1",
            """
            DELETE FROM ordering.outbox WHERE payload->>'table_id'='38';
            DELETE FROM ordering.order_items WHERE order_id IN (SELECT id FROM ordering.orders WHERE table_id='38');
            DELETE FROM ordering.orders WHERE table_id='38';
        """,
        )

    def seed(self, amount=600, status="completed", publish=True):
        order = str(uuid.uuid4())
        item = str(uuid.uuid4())
        message = str(uuid.uuid4())
        payload = {
            "order_id": order,
            "table_id": "38",
            "total": amount,
            "items": [
                {
                    "menu_item_id": item,
                    "item_name": "Synthetic pint",
                    "quantity": 1,
                    "unit_price": amount,
                }
            ],
        }
        sql(
            "pub1",
            f"""
            INSERT INTO ordering.orders(id,table_id,status,total,idempotency_key)
            VALUES ('{order}','38','{status}',{amount},'{uuid.uuid4()}');
            INSERT INTO ordering.order_items(id,order_id,menu_item_id,item_name,quantity,unit_price)
            VALUES ('{uuid.uuid4()}','{order}','{item}','Synthetic pint',1,{amount});
        """,
        )
        if publish:
            sql(
                "pub1",
                f"""INSERT INTO ordering.outbox(id,event_type,routing_key,payload,correlation_id)
                VALUES ('{message}','OrderPlaced','{order}','{json.dumps(payload)}'::jsonb,'{order}');""",
            )
        return order

    def publish_again(self, order):
        payload = sql(
            "pub1",
            f"""SELECT json_build_object(
            'order_id',o.id,'table_id',o.table_id,'total',o.total,
            'items',(SELECT json_agg(json_build_object('menu_item_id',menu_item_id,
                'item_name',item_name,'quantity',quantity,'unit_price',unit_price))
                FROM ordering.order_items WHERE order_id=o.id))
            FROM ordering.orders o WHERE o.id='{order}'""",
        )
        sql(
            "pub1",
            f"""INSERT INTO ordering.outbox(id,event_type,routing_key,payload,correlation_id)
            VALUES ('{uuid.uuid4()}','OrderPlaced','{order}','{payload}'::jsonb,'{order}')""",
        )

    def test_duplicate_order_and_cancel_before_placement(self):
        order = self.seed(status="placed", publish=False)
        self.assertEqual(
            api("POST", f"/orders/{order}/cancellations", port=8101)[0], 200
        )
        # The cancellation reaches Tabs before the placement, leaving a tombstone.
        wait_for(
            lambda: sql(
                "tabs",
                f"SELECT count(*) FROM tab_orders WHERE order_id='{order}' AND cancelled",
            ),
            lambda n: n == "1",
        )
        self.publish_again(order)
        self.publish_again(order)
        wait_for(
            lambda: api("GET", f"/tabs/{self.tab}"), lambda r: len(r[1]["orders"]) == 1
        )
        self.assertEqual(api("GET", f"/tabs/{self.tab}")[1]["total"], 0)

    def test_order_created_after_snapshot_goes_to_next_bill(self):
        self.seed(600, publish=False)
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.settle, "timeout_after_commit")
            wait_for(
                lambda: sql(
                    "tabs",
                    f"SELECT count(*) FROM payments WHERE tab_id='{self.tab}' AND status='pending'",
                ),
                lambda n: n == "1",
            )
            new_order = self.seed(700)
            payment = self.finished(future.result()[1])
        self.assertEqual(payment["amount"], 600)
        current = wait_for(
            lambda: api("GET", "/tables/38/tab"),
            lambda r: r[0] == 200 and r[1]["total"] == 700,
        )[1]
        self.assertNotEqual(current["id"], self.tab)
        self.assertEqual(current["orders"][0]["order_id"], new_order)

    def settle(self, simulate="success", key=None):
        return api(
            "POST",
            f"/tabs/{self.tab}/settlements",
            {"simulate": simulate},
            key or uuid.uuid4(),
        )

    def finished(self, payment):
        return wait_for(
            lambda: api("GET", "/payments/" + payment["id"]),
            lambda result: result[1]["status"] in ("succeeded", "failed"),
        )[1]

    def test_concurrent_creation_and_input_validation(self):
        sql("tabs", f"DELETE FROM tabs WHERE id='{self.tab}'")
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            results = list(
                pool.map(lambda _: api("POST", "/tabs", {"table_id": "038"}), range(12))
            )
        self.assertEqual(sum(code == 201 for code, _ in results), 1)
        self.assertEqual(len({row["id"] for _, row in results}), 1)
        for invalid in ["0", "41", "-1", "x", "٧"]:
            self.assertEqual(api("POST", "/tabs", {"table_id": invalid})[0], 422)
        self.assertEqual(api("GET", "/tables/x/tab")[0], 422)
        self.assertEqual(api("GET", "/tabs/" + str(uuid.uuid4()))[0], 404)

    def test_success_replay_next_bill_and_refunds(self):
        self.seed(1200)
        wait_for(
            lambda: api("GET", f"/tabs/{self.tab}"), lambda r: r[1]["total"] == 1200
        )
        status, active = api("GET", "/tabs")
        self.assertEqual(status, 200)
        self.assertIn(
            {"id": self.tab, "table_id": "38", "status": "open", "total": 1200},
            active["tabs"],
        )
        key = uuid.uuid4()
        status, payment = self.settle(key=key)
        self.assertEqual(self.finished(payment)["status"], "succeeded")
        self.assertNotIn(self.tab, {tab["id"] for tab in api("GET", "/tabs")[1]["tabs"]})
        self.assertEqual(self.settle(key=key)[1]["id"], payment["id"])
        refund_key = uuid.uuid4()
        status, refund = api(
            "POST",
            f"/payments/{payment['id']}/refunds",
            {"amount": 500, "reason": "Synthetic adjustment"},
            refund_key,
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            api(
                "POST",
                f"/payments/{payment['id']}/refunds",
                {"amount": 500, "reason": "Synthetic adjustment"},
                refund_key,
            )[1]["id"],
            refund["id"],
        )
        self.assertEqual(
            api(
                "POST",
                f"/payments/{payment['id']}/refunds",
                {"amount": 701, "reason": "Too much"},
                uuid.uuid4(),
            )[0],
            409,
        )
        self.assertNotEqual(api("POST", "/tabs", {"table_id": "38"})[1]["id"], self.tab)

    def test_delayed_event_is_reconciled_before_charge(self):
        self.seed(900, publish=False)
        payment = self.finished(self.settle()[1])
        self.assertEqual(payment["amount"], 900)
        self.assertEqual(payment["status"], "succeeded")

    def test_staff_cancellation_removes_amount(self):
        order = self.seed(status="preparing")
        wait_for(
            lambda: api("GET", f"/tabs/{self.tab}"), lambda r: r[1]["total"] == 600
        )
        status, _ = api(
            "POST",
            f"/orders/{order}/cancellations",
            {"cancelled_by": "staff", "reason": "Synthetic empty keg"},
            port=8101,
        )
        self.assertEqual(status, 200)
        wait_for(lambda: api("GET", f"/tabs/{self.tab}"), lambda r: r[1]["total"] == 0)
        self.assertEqual(self.finished(self.settle()[1])["amount"], 0)

    def test_unfinished_order_blocks_settlement(self):
        self.seed(status="placed")
        status, payment = self.settle()
        self.assertEqual(status, 409)
        self.assertEqual(payment["last_error"], "orders_not_finished")
        self.assertEqual(api("GET", f"/tabs/{self.tab}")[1]["status"], "open")

    def test_provider_timeout_after_commit_never_double_charges(self):
        self.seed(publish=False)
        payment = self.finished(self.settle("timeout_after_commit")[1])
        self.assertEqual(payment["status"], "succeeded")
        self.assertEqual(
            sql(
                "tabs",
                f"SELECT count(*) FROM provider_operations WHERE id='{payment['id']}'",
            ),
            "1",
        )

    def test_history_limit_refuses_to_charge(self):
        sql(
            "pub1",
            """
            INSERT INTO ordering.orders(id,table_id,status,total,idempotency_key)
            SELECT gen_random_uuid(),'38','completed',1,gen_random_uuid() FROM generate_series(1,500);
            INSERT INTO ordering.order_items(id,order_id,menu_item_id,item_name,quantity,unit_price)
            SELECT gen_random_uuid(),id,gen_random_uuid(),'Synthetic pint',1,1
            FROM ordering.orders WHERE table_id='38';
        """,
        )
        status, payment = self.settle()
        self.assertEqual(status, 409)
        self.assertEqual(payment["last_error"], "reconciliation_history_limit")
        self.assertEqual(api("GET", f"/tabs/{self.tab}")[1]["status"], "open")

    def test_pending_payment_recovers_after_worker_restart(self):
        self.seed(650, publish=False)
        status, payment = self.settle("unavailable")
        self.assertEqual(status, 202)
        self.assertEqual(api("GET", f"/tabs/{self.tab}")[1]["status"], "settling")
        # Restore the simulated dependency, then prove durable work survives restart.
        sql(
            "tabs", f"UPDATE payments SET simulate='success' WHERE id='{payment['id']}'"
        )
        subprocess.run(
            ["docker", "compose", "restart", "tabs-worker-pub1"],
            check=True,
            capture_output=True,
        )
        self.assertEqual(self.finished(payment)["status"], "succeeded")

    def test_decline_reopens_bill(self):
        self.seed(publish=False)
        payment = self.finished(self.settle("decline")[1])
        self.assertEqual(payment["status"], "failed")
        self.assertEqual(api("GET", f"/tabs/{self.tab}")[1]["status"], "open")
        self.assertEqual(self.finished(self.settle()[1])["status"], "succeeded")

    def test_parallel_refunds_cannot_exceed_capture(self):
        self.seed(1000, publish=False)
        payment = self.finished(self.settle()[1])

        def refund(_):
            return api(
                "POST",
                f"/payments/{payment['id']}/refunds",
                {"amount": 600, "reason": "Concurrent test"},
                uuid.uuid4(),
            )[0]

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(refund, range(2)))
        self.assertEqual(sorted(statuses), [200, 409])


if __name__ == "__main__":
    unittest.main()
