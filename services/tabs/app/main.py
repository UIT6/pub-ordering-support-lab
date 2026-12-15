"""Tabs & Payments service (owner: Luna).

Tab lifecycle, settlement saga with a simulated payment provider or Stripe test mode
(PAYMENT_PROVIDER=stripe), and signed provider webhooks.

Bills, simulated payments and refunds, health probes, metrics and JSON logging.
"""

import json
import logging
import os
import socket
import time
from urllib.parse import urlparse

import psycopg
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

from .db import connect
from .tabs import router
from .provider import router as provider_router
from .webhooks import router as webhook_router
from .stripe_provider import router as stripe_router

SERVICE = "tabs"
PUB_ID = os.environ.get("PUB_ID", "pub-1")
RABBITMQ_URL = os.environ.get("RABBITMQ_URL", "amqp://localhost:5672/")
DEPENDENCY_TIMEOUT_S = float(os.environ.get("DEPENDENCY_TIMEOUT_S", "1.0"))


class JsonFormatter(logging.Formatter):
    def format(self, record):
        entry = {
            "ts": self.formatTime(record),
            "level": record.levelname,
            "service": SERVICE,
            "pub_id": PUB_ID,
            "msg": record.getMessage(),
        }
        # Pass these per call: logger.info("...", extra={"trace_id": ..., "order_id": ...})
        for key in ("trace_id", "order_id", "payment_id", "refund_id"):
            if hasattr(record, key):
                entry[key] = getattr(record, key)
        return json.dumps(entry)


handler = logging.StreamHandler()
handler.setFormatter(JsonFormatter())
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), handlers=[handler])
logger = logging.getLogger(SERVICE)

REQUESTS = Counter(
    "http_requests_total",
    "HTTP requests handled",
    ["service", "pub_id", "method", "route", "status"],
)
LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency",
    ["service", "pub_id", "route"],
)

app = FastAPI(title=f"{SERVICE} ({PUB_ID})")
app.include_router(router)
app.include_router(provider_router)
app.include_router(webhook_router)
app.include_router(stripe_router)


@app.exception_handler(psycopg.OperationalError)
async def database_unavailable(request: Request, exc: psycopg.OperationalError):
    logger.warning("database operation unavailable")
    return JSONResponse({"detail": "database_unavailable"}, status_code=503)


@app.middleware("http")
async def record_metrics(request: Request, call_next):
    start = time.perf_counter()
    status = 500  # counted as 500 if the handler raises
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        # Label by route template (/orders/{id}), not the raw path, to keep label count bounded.
        route = request.scope.get("route")
        path = route.path if route else "unmatched"
        REQUESTS.labels(SERVICE, PUB_ID, request.method, path, str(status)).inc()
        LATENCY.labels(SERVICE, PUB_ID, path).observe(time.perf_counter() - start)


def tcp_reachable(url: str, default_port: int) -> bool:
    parsed = urlparse(url)
    try:
        with socket.create_connection(
            (parsed.hostname, parsed.port or default_port), timeout=DEPENDENCY_TIMEOUT_S
        ):
            return True
    except OSError:
        return False


@app.get("/health")
def health():
    """Liveness: the process is up. Never checks dependencies."""
    return {"status": "ok"}


@app.get("/ready")
def ready():
    """Readiness: dependencies reachable. 503 tells callers to route elsewhere."""
    checks = {"rabbitmq": tcp_reachable(RABBITMQ_URL, 5672)}
    try:
        with connect() as conn:
            conn.execute("SELECT id FROM tabs LIMIT 0")
            workers = conn.execute(
                "SELECT count(*) AS n FROM worker_health WHERE heartbeat_at > now() - interval '60 seconds'"
            ).fetchone()["n"]
        checks["database"] = True
        checks["workers"] = workers == 4
    except psycopg.Error:
        checks["database"] = False
    ok = all(checks.values())
    return JSONResponse({"ready": ok, "checks": checks}, status_code=200 if ok else 503)


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
