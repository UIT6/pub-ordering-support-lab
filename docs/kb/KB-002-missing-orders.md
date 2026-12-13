# KB-002: Orders were placed but do not appear on the table's bill

**Applies to:** Tabs & Payments on Docker Compose (laptop or EC2)

## Symptoms
- Staff say an order was taken (the kitchen has it) but it is not on the bill.
- `GET /tables/<table>/tab` shows older orders only.

## Quick checks (in order)
1. `scripts/diagnose.sh`
2. Is `tabs-worker` in the container list? If not, it has stopped.
3. `/ready`: `"workers": false` means the worker has not sent a heartbeat for 60 seconds.
   A worker that stopped less than a minute ago can still show `true`.
4. Queue `tabs.ordering-events`: messages waiting with **0 consumers** means nothing is
   reading them. Messages waiting **with** a consumer means the worker is running but slow
   or failing; check its logs and the dead-letter queue.
5. `tabs.ordering-events.dlq` above 0: some events failed processing repeatedly. Do not
   restart and hope; collect the logs and escalate.

## Fix
- Worker stopped: `docker compose start tabs-worker`.
- Worker running but crashing: `docker compose logs --tail 100 tabs-worker`, then escalate.

## How to confirm it is fixed
- `/ready` returns 200.
- The queue goes back to 0 messages with 1 consumer.
- The bill now lists the missing orders, each once.

## Why nothing is lost
Orders are published to a durable queue and the worker acknowledges each message only after
the bill is updated. It also records each message ID, so a message delivered twice is
applied once.
