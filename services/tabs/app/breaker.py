"""Circuit breaker for the payment provider dependency.

Tenacity gives retries but no breaker; the lecture notes suggest pybreaker or
our own state machine. This is the Lab 3 state machine: N failures inside a
rolling window open the breaker, a cooldown moves it to half-open, one probe
decides the next state.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from enum import IntEnum
from typing import Callable


class BreakerState(IntEnum):
    CLOSED = 0
    HALF_OPEN = 1
    OPEN = 2


class CircuitBreaker:
    def __init__(
        self,
        failure_threshold: int,
        window_s: float,
        reset_timeout_s: float,
        clock: Callable[[], float] = time.monotonic,
        on_state_change: Callable[[BreakerState], None] | None = None,
    ) -> None:
        self._failure_threshold = max(1, failure_threshold)
        self._window_s = window_s
        self._reset_timeout_s = reset_timeout_s
        self._clock = clock
        self._on_state_change = on_state_change
        self._lock = threading.Lock()
        self._failures: deque[float] = deque()
        self._state = BreakerState.CLOSED
        self._opened_at = 0.0
        self._probe_in_flight = False

    @property
    def state(self) -> BreakerState:
        with self._lock:
            return self._state

    def allow(self) -> bool:
        """Return True when a request may be attempted."""
        with self._lock:
            now = self._clock()
            if self._state is BreakerState.CLOSED:
                return True
            if self._state is BreakerState.OPEN:
                if now - self._opened_at >= self._reset_timeout_s:
                    self._transition(BreakerState.HALF_OPEN)
                    self._probe_in_flight = True
                    return True
                return False
            # HALF_OPEN: exactly one probe at a time.
            if self._probe_in_flight:
                return False
            self._probe_in_flight = True
            return True

    def record_success(self) -> None:
        with self._lock:
            self._probe_in_flight = False
            if self._state is not BreakerState.CLOSED:
                self._failures.clear()
                self._transition(BreakerState.CLOSED)

    def record_failure(self) -> None:
        with self._lock:
            self._probe_in_flight = False
            now = self._clock()
            if self._state is BreakerState.HALF_OPEN:
                self._failures.clear()
                self._opened_at = now
                self._transition(BreakerState.OPEN)
                return
            self._failures.append(now)
            cutoff = now - self._window_s
            while self._failures and self._failures[0] < cutoff:
                self._failures.popleft()
            if len(self._failures) >= self._failure_threshold:
                self._opened_at = now
                self._transition(BreakerState.OPEN)

    def _transition(self, state: BreakerState) -> None:
        if state is self._state:
            return
        self._state = state
        if self._on_state_change is not None:
            self._on_state_change(state)
