"""Clocks.

Timeouts, backoff and rate-limit windows are all about time. The benchmark runs on a
:class:`VirtualClock` so a 30 second timeout costs nothing and every run is exactly
reproducible; the MCP proxy runs on the :class:`SystemClock`.
"""

from __future__ import annotations

import time
from typing import Protocol


class Clock(Protocol):
    def now(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class VirtualClock:
    """A clock that only moves when something sleeps on it."""

    def __init__(self, start: float = 0.0) -> None:
        self._now = start
        self._start = start

    def now(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("cannot sleep a negative duration")
        self._now += seconds

    @property
    def elapsed(self) -> float:
        return self._now - self._start


class SystemClock:
    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)
