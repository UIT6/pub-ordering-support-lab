# Lab write-ups

Each incident is written up after it is actually run, from the real output.

| Incident | Ticket | Knowledge base | RCA |
|---|---|---|---|
| 0 Port conflict on first local run (real) | `tickets/INC-000-port-conflict.md` | – | – |
| 1 Security group blocks the API (done) | `tickets/INC-001.md` | `kb/KB-001-api-unreachable.md` | – |
| 2 Worker stopped, orders missing from bills (done) | `tickets/INC-002.md` | `kb/KB-002-missing-orders.md` | `rca/RCA-002.md` |
| 3 Disk full (done) | `tickets/INC-003.md` | – | `rca/RCA-003.md` |
| 4 Database lost, restored from backup (done) | `tickets/INC-004.md` | – | `rca/RCA-004.md` |

Templates: `tickets/_template.md`, `kb/_template.md`, `rca/_template.md`. Screenshots and log
extracts go in `evidence/` (no passwords, keys or IP addresses).
