"""Concurrent workload: representative reads and writes that run during the migration.

Each client is a thread with its own connection (application_name
``lockdrill-workload-N``) and a per-statement timeout, so a blocked query is
recorded as a timeout instead of hanging the run.
"""

from __future__ import annotations

import random
import re
import threading
import time
from dataclasses import dataclass

import psycopg
from psycopg import sql

from .config import WorkloadConfig
from .datagen import param_generators
from .runtime import CancelToken, Clock

PARAM_RE = re.compile(r"%\((\w+)\)s")


@dataclass
class OpResult:
    t: float  # start, seconds since run start
    ms: float
    op: str
    kind: str
    client: int
    status: str  # ok | error | timeout | lock_timeout | cancelled
    sqlstate: str | None = None
    error: str | None = None


def collect_ref_keys(conn: psycopg.Connection, cfg: WorkloadConfig, limit: int = 200_000) -> dict[str, list]:
    keys: dict[str, list] = {}
    for op in cfg.operations:
        for spec in op.params.values():
            if isinstance(spec, dict) and spec.get("gen") == "ref":
                table, col = str(spec.get("table")), str(spec.get("column", "id"))
                k = f"{table}.{col}"
                if k in keys:
                    continue
                q = sql.SQL("SELECT {} FROM {} ORDER BY 1 LIMIT %s").format(
                    sql.Identifier(col), sql.SQL(".").join(sql.Identifier(p) for p in table.split("."))
                )
                keys[k] = [r[0] for r in conn.execute(q, (limit,))]
    return keys


class Workload:
    def __init__(self, cfg: WorkloadConfig, dsn: str, clock: Clock, cancel: CancelToken, keys: dict[str, list]):
        self.cfg = cfg
        self.dsn = dsn
        self.clock = clock
        self.cancel = cancel
        self.keys = keys
        self.stop = threading.Event()
        self.results: list[OpResult] = []
        self._lock = threading.Lock()
        self.threads: list[threading.Thread] = []
        self.pids: dict[int, int] = {}
        self.errors: list[str] = []
        for op in cfg.operations:
            missing = set(PARAM_RE.findall(op.sql)) - set(op.params)
            if missing:
                from .errors import ConfigError

                raise ConfigError(f"workload operation {op.name!r} uses undefined params: {', '.join(sorted(missing))}")

    def start(self) -> None:
        self.cancel.on_cancel(self.stop.set)
        mixed = [o for o in self.cfg.operations if not o.dedicated]
        for i in range(self.cfg.clients if mixed else 0):
            t = threading.Thread(target=self._client, args=(i, mixed), name=f"lockdrill-workload-{i}", daemon=True)
            self.threads.append(t)
            t.start()
        for j, op in enumerate(o for o in self.cfg.operations if o.dedicated):
            i = self.cfg.clients + j
            t = threading.Thread(target=self._client, args=(i, [op]), name=f"lockdrill-workload-{i}", daemon=True)
            self.threads.append(t)
            t.start()

    def _connect(self, i: int) -> psycopg.Connection:
        conn = psycopg.connect(self.dsn, autocommit=True, application_name=f"lockdrill-workload-{i}", connect_timeout=5)
        conn.execute(f"SET statement_timeout = {int(self.cfg.statement_timeout * 1000)}")
        self.pids[i] = conn.info.backend_pid
        return conn

    def _client(self, i: int, ops) -> None:
        rng = random.Random(self.cfg.seed * 7919 + i)
        weights = [o.weight for o in ops]
        gens = {o.name: param_generators(o.params, self.cfg.seed + i, self.keys, f"workload.{o.name}") for o in ops}
        conn = None
        n = 0
        while not self.stop.is_set():
            if conn is None or conn.closed:
                try:
                    conn = self._connect(i)
                except psycopg.Error as exc:
                    self.errors.append(f"client {i}: connect failed: {str(exc).strip()[:200]}")
                    self.stop.wait(0.5)
                    continue
            op = rng.choices(ops, weights=weights)[0]
            params = {k: g(n) for k, g in gens[op.name].items()}
            n += 1
            t = self.clock.now()
            t0 = time.perf_counter()
            status, state, err = "ok", None, None
            held_ms = None
            try:
                if op.hold:
                    conn.execute("BEGIN")
                    try:
                        conn.execute(op.sql, params, prepare=False)
                        held_ms = (time.perf_counter() - t0) * 1000  # latency excludes the deliberate hold
                        self.stop.wait(op.hold)
                    finally:
                        if not conn.closed:
                            conn.execute("ROLLBACK")
                else:
                    conn.execute(op.sql, params, prepare=False)
            except psycopg.errors.QueryCanceled as exc:
                status = "cancelled" if self.stop.is_set() else "timeout"
                state, err = exc.sqlstate, str(exc).strip().splitlines()[0]
            except psycopg.errors.LockNotAvailable as exc:
                status, state, err = "lock_timeout", exc.sqlstate, str(exc).strip().splitlines()[0]
            except psycopg.OperationalError as exc:
                status, state, err = "error", getattr(exc, "sqlstate", None), str(exc).strip().splitlines()[0][:300] if str(exc).strip() else "connection error"
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                conn = None
            except psycopg.Error as exc:
                status, state, err = "error", exc.sqlstate, str(exc).strip().splitlines()[0][:300]
            ms = held_ms if (held_ms is not None and status == "ok") else (time.perf_counter() - t0) * 1000
            with self._lock:
                self.results.append(OpResult(t=t, ms=round(ms, 3), op=op.name, kind=op.kind, client=i, status=status, sqlstate=state, error=err))
            if self.cfg.think_time:
                self.stop.wait(self.cfg.think_time)
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    def interrupt(self) -> None:
        """Stop clients; queries in flight are cancelled by the caller via pg_cancel_backend."""
        self.stop.set()

    def join(self, timeout: float = 10) -> None:
        end = time.monotonic() + timeout
        for t in self.threads:
            t.join(max(0.0, end - time.monotonic()))
