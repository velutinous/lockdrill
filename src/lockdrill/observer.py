"""Lock observation.

A dedicated connection samples ``pg_stat_activity``, ``pg_blocking_pids()`` and
``pg_locks`` at a fixed interval (default 50 ms) and turns the samples into
intervals: who waited, for how long, and which session blocked them; and which
relation locks the migration session held over time.

Sampling can miss waits shorter than the interval; the report states the
interval so readers know the resolution.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

import psycopg

from .runtime import CancelToken, Clock

BLOCKED_SQL = """
SELECT a.pid, a.application_name, a.wait_event_type, a.wait_event,
       pg_blocking_pids(a.pid) AS blockers, left(a.query, 300) AS query
FROM pg_stat_activity a
WHERE a.datname = current_database()
  AND a.pid <> pg_backend_pid()
  AND a.wait_event_type = 'Lock'
"""

NAMES_SQL = """
SELECT pid, application_name FROM pg_stat_activity WHERE datname = current_database()
"""

HELD_SQL = """
SELECT l.pid, l.mode, l.granted, coalesce(n.nspname || '.' || c.relname, 'new object (oid ' || l.relation || ')') AS rel
FROM pg_locks l
LEFT JOIN pg_class c ON c.oid = l.relation
LEFT JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE l.locktype = 'relation' AND l.pid = ANY(%s)
  AND coalesce(n.nspname, '') NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
"""


@dataclass
class Interval:
    start: float
    end: float
    data: dict = field(default_factory=dict)


class LockObserver:
    def __init__(self, dsn: str, clock: Clock, cancel: CancelToken, interval: float = 0.05):
        self.dsn = dsn
        self.clock = clock
        self.cancel = cancel
        self.interval = interval
        self.stop = threading.Event()
        self.migration_pid: int | None = None
        self.samples = 0
        self.errors: list[str] = []
        self._open_waits: dict[tuple, Interval] = {}
        self.waits: list[Interval] = []
        self._open_held: dict[tuple, Interval] = {}
        self.held: list[Interval] = []
        self.thread = threading.Thread(target=self._run, name="lockdrill-observer", daemon=True)
        self.max_sample_ms = 0.0
        self.conn: psycopg.Connection | None = None

    def start(self) -> None:
        self.conn = psycopg.connect(self.dsn, autocommit=True, application_name="lockdrill-observer", connect_timeout=5)
        self.conn.execute("SET statement_timeout = 2000")
        self.thread.start()

    def _run(self) -> None:
        assert self.conn is not None
        names: dict[int, str] = {}
        while not self.stop.is_set():
            t_start = time.perf_counter()
            now = self.clock.now()
            try:
                blocked = self.conn.execute(BLOCKED_SQL).fetchall()
                need = {p for r in blocked for p in (r[4] or [])} | {r[0] for r in blocked}
                if need - set(names):
                    names = {pid: app for pid, app in self.conn.execute(NAMES_SQL).fetchall()}
                seen_waits = set()
                for pid, app, _wtype, wevent, blockers, query in blocked:
                    key = (pid, wevent, tuple(sorted(blockers or [])))
                    seen_waits.add(key)
                    if key in self._open_waits:
                        self._open_waits[key].end = now
                    else:
                        self._open_waits[key] = Interval(
                            start=now,
                            end=now,
                            data={
                                "pid": pid,
                                "session": app or f"pid {pid}",
                                "wait_event": wevent,
                                "blocked_by": sorted({names.get(b, f"pid {b}") for b in (blockers or [])}),
                                "query": query,
                            },
                        )
                for key in list(self._open_waits):
                    if key not in seen_waits:
                        self.waits.append(self._open_waits.pop(key))
                seen_held = set()
                if self.migration_pid:
                    for _pid, mode, granted, rel in self.conn.execute(HELD_SQL, ([self.migration_pid],)).fetchall():
                        key = (rel, mode, granted)
                        seen_held.add(key)
                        if key in self._open_held:
                            self._open_held[key].end = now
                        else:
                            self._open_held[key] = Interval(start=now, end=now, data={"relation": rel, "mode": mode, "granted": granted})
                for key in list(self._open_held):
                    if key not in seen_held:
                        self.held.append(self._open_held.pop(key))
                self.samples += 1
            except psycopg.Error as exc:
                if len(self.errors) < 20:
                    self.errors.append(str(exc).strip().splitlines()[0][:200] if str(exc).strip() else type(exc).__name__)
                if self.conn.closed:
                    try:
                        self.conn = psycopg.connect(self.dsn, autocommit=True, application_name="lockdrill-observer", connect_timeout=5)
                    except psycopg.Error:
                        self.stop.wait(0.5)
            took = (time.perf_counter() - t_start) * 1000
            self.max_sample_ms = max(self.max_sample_ms, took)
            self.stop.wait(max(0.0, self.interval - took / 1000))

    def cancel_backends(self, pids: list[int]) -> None:
        """Interrupt running queries (used on cancellation). Uses a fresh connection."""
        if not pids:
            return
        try:
            with psycopg.connect(self.dsn, autocommit=True, connect_timeout=3) as c:
                c.execute("SELECT pg_cancel_backend(p) FROM unnest(%s::int[]) p", (pids,))
        except psycopg.Error:
            pass

    def finish(self) -> None:
        self.stop.set()
        self.thread.join(5)
        now = self.clock.now()
        for iv in self._open_waits.values():
            iv.end = now
            self.waits.append(iv)
        for iv in self._open_held.values():
            iv.end = now
            self.held.append(iv)
        self._open_waits.clear()
        self._open_held.clear()
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:  # noqa: BLE001
                pass
        # Each sample covers one interval: extend single-sample waits by the interval so
        # duration is an upper bound rather than zero.
        for iv in self.waits + self.held:
            iv.end = round(iv.end + self.interval, 4)
