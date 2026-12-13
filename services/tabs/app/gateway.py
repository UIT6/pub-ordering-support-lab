"""HTTP dependency protection. Provider retries always carry the operation UUID."""

import os
from uuid import UUID, uuid4
import httpx
from tenacity import (
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_random_exponential,
)
from prometheus_client import Counter, Gauge

from .breaker import CircuitBreaker

CALLS = Counter(
    "tabs_dependency_calls_total", "Dependency outcomes", ["dependency", "outcome"]
)
BREAKER = Gauge("tabs_provider_breaker_state", "0 closed, 1 half-open, 2 open")
provider_breaker = CircuitBreaker(
    int(os.getenv("PROVIDER_BREAKER_THRESHOLD", "5")),
    10,
    float(os.getenv("PROVIDER_BREAKER_COOLDOWN_S", "10")),
    on_state_change=lambda state: BREAKER.set(int(state)),
)


class Unavailable(Exception):
    pass


class Rejected(Exception):
    def __init__(self, detail):
        self.detail = detail
        super().__init__(detail)


def call(dependency, method, path, body=None):
    if dependency == "ordering":
        base = os.getenv("ORDERING_URL", "http://localhost:8101")
        timeout = float(os.getenv("ORDERING_TIMEOUT_S", "5"))
    else:
        base = os.getenv("PROVIDER_URL", "http://localhost:8000/simulated-provider")
        timeout = float(os.getenv("PROVIDER_TIMEOUT_S", "0.5"))
        if not provider_breaker.allow():
            CALLS.labels(dependency, "circuit_open").inc()
            raise Unavailable("provider_circuit_open")
    try:
        for attempt in Retrying(
            stop=stop_after_attempt(int(os.getenv("DEPENDENCY_RETRY_ATTEMPTS", "3"))),
            wait=wait_random_exponential(multiplier=0.1, max=1),
            retry=retry_if_exception_type(Unavailable),
            reraise=True,
        ):
            with attempt:
                try:
                    with httpx.Client(
                        timeout=httpx.Timeout(timeout, connect=min(timeout, 0.5))
                    ) as client:
                        operation = (body or {}).get("id") or path.split("/")[-1]
                        try:
                            trace_id = UUID(operation).hex
                        except (ValueError, TypeError):
                            trace_id = uuid4().hex
                        response = client.request(
                            method,
                            base + path,
                            json=body,
                            headers={
                                "traceparent": f"00-{trace_id}-{uuid4().hex[:16]}-01"
                            },
                        )
                except httpx.TransportError as error:
                    raise Unavailable("dependency_transport_error") from error
                if response.status_code >= 500 or response.status_code == 429:
                    raise Unavailable("dependency_unavailable")
                data = response.json()
                if response.status_code >= 400:
                    raise Rejected(data.get("detail", "dependency_rejected"))
        if dependency == "provider":
            provider_breaker.record_success()
        CALLS.labels(dependency, "success").inc()
        return data
    except Rejected:
        if dependency == "provider":
            provider_breaker.record_success()
        CALLS.labels(dependency, "rejected").inc()
        raise
    except (Unavailable, ValueError) as error:
        if dependency == "provider":
            provider_breaker.record_failure()
        CALLS.labels(dependency, "unavailable").inc()
        raise Unavailable(str(error)) from error
