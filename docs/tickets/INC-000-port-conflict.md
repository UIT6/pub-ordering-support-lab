# INC-000: Smoke test fails after first start; order stub unreachable on port 8101

*A real issue from the first local run on a MacBook (Docker Desktop), not an injected fault.*

| Field | Value |
|---|---|
| Reported | 2026-12-13, first `docker compose up` of the lab on a laptop |
| Priority | P3 (local development environment, no customer impact) |
| Status | Resolved |
| Time to resolve | about 15 minutes |

## Symptoms
1. `docker compose up -d --build` stopped with `Bind for 0.0.0.0:9090 failed: port is already allocated`.
2. The smoke test then failed with HTTP **422** when placing an order.
3. After the other stacks were stopped and the lab restarted, the smoke test failed again:
   `Failed to connect to localhost port 8101 ... Couldn't connect to server`.

## Investigation
| Check | Result | What it showed |
|---|---|---|
| Read the compose error | port 9090 already allocated | another process was using the lab's ports |
| `docker ps --format '{{.Names}}'` | two older stacks running (the original team project and another project) | they held 8101, 8104, 9090 and 15672 |
| Why 422? | the smoke test reached the **team project's** Ordering service on 8101, which expects a different request body | a 4xx can mean "right port, wrong service", not just bad input |
| Stopped the other stacks, `docker compose up -d`, smoke test | 8101 refused | |
| `docker compose logs order-stub` | `Uvicorn running on http://0.0.0.0:8000` | the application itself was healthy |
| `docker compose ps -a`, PORTS column | `tabs`: `0.0.0.0:8104->8000/tcp`; `order-stub`: only `8000/tcp`; `prometheus`: only `9090/tcp` | order-stub and prometheus had **no host port mapping** |

## Root cause
The two containers were created during the first `up`, while their host ports were taken.
Docker could not bind the ports then, and a later restart reused the same container
configuration without the mapping. The service was running but unreachable from the host.

## Resolution
```bash
docker ps --format '{{.Names}}' | grep -v '^pub-ordering-support-lab-' | xargs docker stop
docker compose up -d --force-recreate order-stub prometheus
scripts/smoke_test.sh   # PASS
```

## Follow-up
- README: added a "Port already allocated?" note.
- `PROMETHEUS_PORT` can be changed in `.env`.
- The smoke test now waits for the order stub as well as Tabs and names which one is unreachable.

## Lesson
"Logs say it is running" and "I can reach it" are different checks. When an app logs that it is
listening but clients are refused, check the port mapping (`docker compose ps`, `ss -ltnp`)
before the application.
