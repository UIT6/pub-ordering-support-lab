# Pub Ordering – Support and Recovery Lab

A hands-on support lab built around **Tabs & Payments**, the payment service I owned in a four-person
distributed-systems project at University College Dublin (COMP41720, autumn 2026).

The lab runs the service on its own, deploys it to a small AWS EC2 instance, then breaks it on purpose.
Each incident is written up the way a support team would: a ticket, the investigation, the fix,
a knowledge-base article and a root-cause analysis.

> **What is mine:** the Tabs & Payments service (`services/tabs`), the order stub, the deployment and
> fault scripts, and all lab documentation. The other services in the original team project
> (ordering, fulfilment, inventory, recommender, head office) were written by teammates and are not included.

## What the service does

Tabs keeps a running bill per pub table. When a customer pays, it runs a settlement saga against a
simulated payment provider:

- idempotency keys so a retried payment never charges twice,
- a persisted state for every step (`preparing → pending → captured → succeeded`),
- retries with backoff and a circuit breaker around the provider,
- HMAC-signed provider webhooks with replay protection and deduplication,
- an optional **Stripe test-mode** provider: PaymentIntents and Refunds with idempotency keys, and
  Stripe-signed webhooks verified with the official SDK ([setup](services/tabs/README.md#stripe-test-mode)),
- RabbitMQ consumers that are idempotent, with a dead-letter queue,
- `/health`, `/ready` and Prometheus `/metrics`, and JSON logs.

```mermaid
flowchart LR
  C[Customer / curl] -->|POST /orders| S[order-stub]
  S -->|OrderPlaced| R[(RabbitMQ)]
  R --> W[tabs-worker]
  C -->|POST /tabs, /settlements| T[tabs API]
  T --> P[(PostgreSQL)]
  W --> P
  T -->|GET /orders at checkout| S
  T -->|charge| SP[simulated provider]
  SP -->|signed webhook| T
  M[Prometheus] -->|scrape /metrics| T
```

The **order stub** stands in for the team's Ordering service: it publishes `OrderPlaced` events and answers
`GET /orders`, which is all Tabs needs from Ordering.

## Run it locally

Requires Docker with Compose v2. About 1.5 GB of RAM.

```bash
docker compose up -d --build
scripts/smoke_test.sh          # places two orders, opens a bill and pays it -> PASS
```

| URL | What |
|---|---|
| http://localhost:8104/docs | Tabs API |
| http://localhost:8101/docs | Order stub API |
| http://localhost:15672 | RabbitMQ management (user `pub`) |
| http://localhost:9090 | Prometheus |

**Port already allocated?** Another stack is using 8101, 8104, 9090 or 15672 (for example the original
team project). Stop it with `docker compose down` in its folder, or set `PROMETHEUS_PORT` in `.env`.
`scripts/smoke_test.sh` would otherwise talk to the other stack's services.

Copy `.env.example` to `.env` and change the passwords before running anywhere other than your laptop.

## Lab plan

| # | Incident | Skills shown |
|---|---|---|
| 1 | Security group blocks the API port | AWS networking, telling a timeout from a refused connection |
| 2 | Tabs worker stops; orders stop reaching bills | Health vs readiness, queue backlog, at-least-once recovery |
| 3 | Disk fills up; the database stops accepting writes | Linux diagnostics, CloudWatch alarm, safe clean-up |
| 4 | Database lost; restore from backup | Scheduled backups, restore, verifying data after recovery |

Fault scripts: `lab/faults/` (each states its hypothesis first). First-response checks: `scripts/diagnose.sh`.
Backups: `scripts/backup_db.sh` and `scripts/restore_db.sh`. Write-ups: `docs/`.

## Example: the disk-full incident in CloudWatch

![CloudWatch disk_used_percent for the lab instance: steady around 40%, jumping to 100% at 18:29 when the disk was filled, and back to 40% at 18:42](docs/evidence/inc-003-cloudwatch-disk.png)

The alarm fired after two minutes above 85% and cleared after the clean-up. During the outage every
application health check stayed green; see [RCA-003](docs/rca/RCA-003.md) for why.

## Cost control

The AWS part runs on one small instance for a few short sessions and is deleted afterwards.
Evidence (screenshots, logs, metrics) is kept in `docs/evidence/`. See `infra/aws/README.md`.
