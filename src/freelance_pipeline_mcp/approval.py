"""Prepared writes that wait for the user's yes.

A write tool never saves on its own. It prepares the change and returns a preview with a one-time
token; `confirm_write` saves it. The token lives in memory for a few minutes, so an old or repeated
confirmation does nothing.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .storage import Row


@dataclass(frozen=True)
class RowWrite:
    """One row to create or update. `before` is the row the preview was built from."""

    sheet: str
    key: str
    before: Row | None
    values: Row


@dataclass(frozen=True)
class Plan:
    tool: str
    writes: list[RowWrite]


class PendingWrites:
    def __init__(self, ttl_seconds: int = 600, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._plans: dict[str, tuple[float, Plan]] = {}

    def add(self, plan: Plan) -> str:
        token = secrets.token_hex(4)
        with self._lock:
            now = self._clock()
            self._plans = {t: p for t, p in self._plans.items() if p[0] > now}
            self._plans[token] = (now + self.ttl_seconds, plan)
        return token

    def take(self, token: str) -> Plan | None:
        """The plan for this token, once. None if unknown, used or expired."""
        with self._lock:
            expires, plan = self._plans.pop(token.strip(), (0.0, None))
        return plan if plan and expires > self._clock() else None
