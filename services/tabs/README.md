# Tabs & Payments

Owner is Yuetong Liu (Luna). Pay-at-end was agreed with Kaiwen in chat.
All amounts are integer euro cents. Times are ISO-8601 UTC. Synthetic data only.

## Start

In this lab repository, run `docker compose up -d --build` from the root. The original team
repository started it alongside the other pubs' services; here an order stub replaces Ordering.

The initializer creates a dedicated `tabs` database on PostgreSQL, then applies versioned SQL
migrations transactionally. `tabs_owner` cannot log in. `tabs_app` has business-table DML
permissions. Set `TABS_DB_PASSWORD` in the ignored root `.env` to override the local default.

API docs are at `http://localhost:8104/docs`.

## API

| Method | Path | Behaviour |
|---|---|---|
| POST | `/tabs` | Body `{"table_id":"7"}`. 201 creates a bill, 200 returns its existing open bill, 409 means it is settling. |
| GET | `/tabs` | `{ tabs: [{ id, table_id, status, total }] }` for open and settling bills, sorted by table number. |
| GET | `/tabs/{id}` | Bill, order-price snapshots, EUR total, payment and refund records. |
| GET | `/tables/{table_id}/tab` | Current open or settling bill, or 404. |
| POST | `/tabs/{id}/settlements` | Requires UUID `Idempotency-Key`. Optional simulation body described below. |
| GET | `/payments/{id}` | Durable settlement status, amount and last error. |
| POST | `/payments/{id}/refunds` | UUID `Idempotency-Key`, body `{"amount":500,"reason":"Staff adjustment"}`. |
| GET | `/refunds/{id}` | Refund status and reason. |
| GET | `/health` | Process liveness. |
| POST | `/webhooks/provider` | Signed provider webhook (see below). 200 applied, duplicate or already final; 401 bad signature; 404 unknown operation; 409 amount mismatch. |
| GET | `/ready` | Database, RabbitMQ reachability and all four worker heartbeats. |
| GET | `/metrics` | HTTP and dependency metrics. |

Settlement/refund requests return 200 on success, 202 while recovery is pending,
402 for a declined provider operation, and 409 for business conflicts. Invalid inputs
return 422, absent resources 404, and unavailable database operations 503.
Replaying an idempotency key returns the same operation. Reusing it with different
parameters returns 409. A definitive failed settlement needs a new key for a new attempt.

## Integration with Ordering

The normal path consumes `OrderPlaced` and `OrderCancelled` from `ordering.events`
using durable quorum queue `tabs.ordering-events`. Messages are acknowledged only
when the bill changes and message-ID record commit together. Order IDs also deduplicate
business entries. A cancellation arriving before placement leaves a tombstone.
Retryable or malformed deliveries are requeued with a broker-enforced limit, then
sent to `tabs.ordering-events.dlq`. Unrelated event types are acknowledged and logged.
Declare the queue before placing orders, otherwise historical events may be absent.

At checkout Tabs calls the existing `GET /orders?table_id=7&limit=500`. This is the
interface Kaiwen proposed for reconciliation. Tabs excludes orders already assigned
to earlier bills, fills missing entries, and fixes the selected order IDs and amount
in one local transaction. Orders outside that selection remain unpaid and enter the
next bill after successful settlement. Ordering continues accepting orders.
If payment is declined, the bill reopens and those later orders rejoin it.

The current implementation requires every selected order to be `completed` or
`cancelled` before payment. This is a provisional Tabs rule to keep still-preparing
orders and their cancellation outcomes out of a charge. `orders_not_finished` returns
409 and leaves the bill open. The frontend can ask the customer to wait.

The current GET endpoint caps results and has no pagination. If the response reaches
500 rows, Tabs returns `reconciliation_history_limit` and refuses payment. Raising
Ordering's cap or adding pagination needs agreement with its owner. No Ordering source
files are changed by this service.

Partial-line voids/substitution pricing await the shared event contract. Existing whole
order cancellation removes the order from an unpaid bill. The explicit refund API
supports staff-approved monetary adjustments to a successful payment.

## Settlement and recovery

The persisted steps are `preparing` → `pending` → `captured` → `succeeded`.
A definitive provider decline goes through `declined` → `failed`, reopening the bill.
The amount and selected orders are fixed before provider contact. A timeout leaves
`pending`, since a charge may already exist. Every retry uses the same operation UUID.
Once capture is known, closing the bill and creating `TabSettled` share a transaction.

The worker container supervises four separate processes for consumption, outbox
publishing, payment/refund recovery and simulated provider webhook delivery. Each process owns its connections. A failed
process restarts the container. Temporary dependency errors reconnect with backoff.
Recovery continues pending financial operations until their outcome is known. The
provider circuit breaker bounds repeated calls during an outage.

Refund creation locks the payment and reserves its amount. Pending plus successful
refunds cannot exceed the capture, including concurrent requests. A declined refund
releases its reservation. Ambiguous outcomes keep their reservation until reconciled.

## Provider webhooks

Real payment providers report outcomes asynchronously with signed webhooks, so the
simulated provider does too. Tabs still gets the synchronous response; the webhook is
a second, independent path to the same outcome, and either may arrive first.

**Sending (provider side).** Each new charge or refund writes a
`provider_webhook_deliveries` row in the same transaction as the operation, so a
committed operation always has a webhook to send. The worker's `webhooks` process posts
due rows to `PROVIDER_WEBHOOK_URL` with header
`Provider-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256 of "t." + raw body>`.
A non-2xx answer or network error is retried with exponential backoff and jitter
(`WEBHOOK_BACKOFF_BASE_S`, doubling, capped at 5 minutes) until `WEBHOOK_MAX_ATTEMPTS`
(6), after which the row is marked `failed`. A replayed provider call queues nothing new.

**Receiving (Tabs side).** `POST /webhooks/provider` checks the signature over the raw
body with a constant-time comparison and refuses timestamps more than
`WEBHOOK_TOLERANCE_S` (300) away, before parsing anything. It then:

- answers 404 without recording anything when the operation is unknown, so a webhook
  that overtakes Tabs' own commit is applied on a later retry;
- refuses an amount that differs from the local record (409);
- records the event ID in `received_webhook_events`; a redelivered ID returns
  `duplicate` and changes nothing;
- moves only a `pending` payment or refund forward. The synchronous response uses the
  same guard, so `TabSettled` and `PaymentRefunded` are queued exactly once whichever
  path arrives first. Closing the bill reuses the settlement session lock.

The recovery worker still polls pending operations, so a lost or permanently failed
webhook delays an outcome but never loses one. Both sides read the shared key from
`PROVIDER_WEBHOOK_SECRET`; without it the endpoint answers 503 and delivery pauses.
Metrics: `tabs_webhooks_received_total{outcome}` and
`tabs_provider_webhook_deliveries_total{outcome}`.

## Outgoing events

The outbox publishes `TabSettled`, `PaymentFailed` and `PaymentRefunded` on durable
topic exchange `tabs.events`, with the common message envelope and version 1.
Bill events carry `tab_id`, `payment_id`, `table_id`, `amount`, `currency`.
Refund events carry `refund_id`, `payment_id`, `amount`, `currency`, `reason`.
Correlation/routing uses tab ID for bill events and payment ID for refunds.
Consumers must declare their queues and bind before events are published, deduplicate
`message_id`, and accept additional fields. Head-office subscription needs its owner's
integration. Publisher confirms precede marking rows published, so replay is possible.

## Stripe test mode

Set `PAYMENT_PROVIDER=stripe` to charge through Stripe's **test mode** instead of the
simulator. Nothing else in the settlement saga changes: the same pending -> captured
state machine, recovery worker and circuit breaker apply.

| Step | What Tabs does |
|---|---|
| Charge | `PaymentIntent.create` (EUR, confirmed, `metadata.payment_id`) with idempotency key `tabs-charge-<payment id>`. The `pi_...` ID is stored in `payments.provider_ref`; later retries read that PaymentIntent instead of creating one. |
| Decline | A `card_declined` error fails the payment and reopens the tab, like a simulated decline. |
| Refund | `Refund.create` against the stored PaymentIntent with key `tabs-refund-<refund id>`. A `pending` refund stays pending until the webhook or recovery worker sees it finish. |
| Webhook | `POST /webhooks/stripe` verifies `Stripe-Signature` with `stripe.Webhook.construct_event` (5-minute tolerance), rejects live-mode events, records each `evt_...` ID once, and applies `payment_intent.succeeded`, `payment_intent.payment_failed` and `refund.*` through the same code as the simulated provider's webhook. |

Safety: only `sk_test_`/`rk_test_` keys are accepted; card data never reaches Tabs.
The `simulate` field picks Stripe's test PaymentMethods: `success` -> `pm_card_visa`,
`decline` -> `pm_card_chargeDeclined` (other values behave like `success`).
Stripe's minimum charge is EUR 0.50; a fully cancelled bill (amount 0) is not sent.

Run it locally:

```bash
# 1. Test API key from https://dashboard.stripe.com/test/apikeys
export PAYMENT_PROVIDER=stripe STRIPE_SECRET_KEY=sk_test_...
# 2. Forward test webhooks to pub-1 Tabs; this prints the whsec_ secret
stripe listen --forward-to localhost:8104/webhooks/stripe \
  --events payment_intent.succeeded,payment_intent.payment_failed,refund.created,refund.updated,refund.failed
export STRIPE_WEBHOOK_SECRET=whsec_...
# 3. Restart Tabs with the new environment, then settle a bill as usual
docker compose up -d --force-recreate tabs tabs-worker
scripts/smoke_test.sh   # places orders and pays the bill, now through Stripe
```

The charge then appears under Payments in the Stripe test dashboard, and the
`stripe listen` window shows each webhook and Tabs' response.

Offline tests (fake Stripe API, real signature checks):

```bash
RUN_TABS_WEBHOOK_TESTS=1 PGHOST=localhost PGDATABASE=tabs_webhook_test \
    python -m unittest tests.test_stripe -v
```

## Simulated provider and fault injection

`POST /simulated-provider/charges` and `/simulated-provider/refunds` provide local,
persisted operation-ID deduplication. They share the Tabs database for this simulator.
No real payment credentials or card numbers are accepted. The API currently has no
customer/staff authentication, including the simulator and refund route.

Settlement and refund bodies accept a `simulate` field for the demo.

| Value | Result |
|---|---|
| `success` | Normal successful operation. |
| `decline` | Definitive decline. |
| `timeout_after_commit` | Provider commits then delays its first response. Replay finds the single operation. |
| `unavailable` | 503 on every attempt, exercising retries and the breaker. |

To restore a deliberately unavailable operation in a local demo, update only that
operation's `simulate` column to `success` using the database admin, then poll its GET
endpoint. The integration test demonstrates this restoration and worker restart.
Configurable environment variables include `PROVIDER_TIMEOUT_S` (0.5),
`ORDERING_TIMEOUT_S` (5), `DEPENDENCY_RETRY_ATTEMPTS` (3),
`PROVIDER_BREAKER_THRESHOLD` (5), `PROVIDER_BREAKER_COOLDOWN_S` (10),
`RECOVERY_INTERVAL_S` (2), and `TABLE_COUNT` (40).

## Verify

Run from the repository root against the running pub-1 services. Table 38 must be
empty and reserved during the test. Tests refuse to clear pre-existing table data.
They create synthetic orders directly in the test fixture to represent completed
Fulfilment work, then exercise HTTP and real RabbitMQ/outbox delivery.

```bash
RUN_TABS_INTEGRATION=1 python3 -m unittest discover -s services/tabs/tests -v
```

The webhook tests need only an empty, disposable PostgreSQL database (no Docker,
RabbitMQ or Ordering). They cover signatures, stale and tampered requests, redelivery,
ordering against the synchronous response, and delivery retries:

```bash
cd services/tabs
RUN_TABS_WEBHOOK_TESTS=1 PGHOST=localhost PGDATABASE=tabs_webhook_test \
    python -m unittest tests.test_webhooks -v
```

Observe API/worker logs and the Grafana HTTP dashboard. To break and recover locally,
restart `tabs-worker-pub1`, stop/start RabbitMQ, or use the simulation modes above.
The bill and operation records persist across container restarts.
