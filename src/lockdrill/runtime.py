"""Shared run-time helpers: a monotonic clock and a cancellation token."""

from __future__ import annotations

import threading
import time
from typing import Callable

from .errors import Cancelled, DeadlineExceeded


class Clock:
    def __init__(self) -> None:
        self.t0 = time.monotonic()
        self.wall0 = time.time()

    def now(self) -> float:
        return round(time.monotonic() - self.t0, 4)


class CancelToken:
    """Set on SIGINT/SIGTERM or when the total deadline passes.

    Callbacks registered with ``on_cancel`` run once, from the thread that cancels,
    and are used to interrupt running queries (pg_cancel_backend).
    """

    def __init__(self, deadline_seconds: float | None = None) -> None:
        self.event = threading.Event()
        self.reason: str | None = None
        self.deadline = time.monotonic() + deadline_seconds if deadline_seconds else None
        self._callbacks: list[Callable[[], None]] = []
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        if deadline_seconds:
            self._timer = threading.Timer(deadline_seconds, self.cancel, args=("deadline",))
            self._timer.daemon = True
            self._timer.start()

    def on_cancel(self, cb: Callable[[], None]) -> None:
        with self._lock:
            self._callbacks.append(cb)

    def cancel(self, reason: str = "user") -> None:
        with self._lock:
            if self.event.is_set():
                return
            self.reason = reason
            self.event.set()
            cbs = list(self._callbacks)
        for cb in cbs:
            try:
                cb()
            except Exception:  # noqa: BLE001 - best effort interruption
                pass

    @property
    def cancelled(self) -> bool:
        return self.event.is_set()

    def check(self) -> None:
        if self.event.is_set():
            if self.reason == "deadline":
                raise DeadlineExceeded("run exceeded limits.total_timeout")
            raise Cancelled(f"run cancelled ({self.reason})")

    def close(self) -> None:
        if self._timer:
            self._timer.cancel()

    def sleep(self, seconds: float) -> None:
        """Sleep that wakes up early on cancellation."""
        self.event.wait(seconds)
