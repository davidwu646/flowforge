"""Clock abstraction for deterministic timing and deadline checks."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Protocol


class Clock(Protocol):
    """Minimal clock interface injected into the workflow runner."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC timestamp."""

    def monotonic(self) -> float:
        """Return a monotonic clock value in seconds for duration calculations."""


class SystemClock:
    """Default clock backed by the standard library."""

    __slots__ = ()

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def monotonic(self) -> float:
        return time.monotonic()
