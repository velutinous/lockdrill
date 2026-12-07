"""Migration execution with per-statement evidence.

Runs each plan the way its framework would (transaction boundaries and version
bookkeeping come from the adapter) but one statement at a time, recording for
each statement: start, duration, outcome, SQLSTATE, the relation locks the
session held afterwards (inside a transaction), and whether a table or index
was rewritten (``pg_class.relfilenode`` changed).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import psycopg

from .adapters import MigrationAdapter, Plan
from .runtime import CancelToken, Clock
from .snapshot import relfilenodes, snapshot

OWN_LOCKS_SQL = """
SELECT l.mode, n.nspname || '.' || c.relname
FROM pg_locks l JOIN pg_class c ON c.oid = l.relation JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE l.pid = pg_backend_pid() AND l.locktype = 'relation' AND l.granted
  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
"""

LOCK_STRENGTH = [
    "AccessShareLock",
    "RowShareLock",
    "RowExclusiveLock",
    "ShareUpdateExclusiveLock",
    "ShareLock",
    "ShareRowExclusiveLock",
    "ExclusiveLock",
    "AccessExclusiveLock",
]


@dataclass
class StatementResult:
    index: int
    sql: str
    start: float | None = None
    end: float | None = None
    status: str = "not run"  # ok | error | timeout | lock_timeout | cancelled | not run | rolled back
    sqlstate: str | None = None
    error: str | None = None
    locks: list[dict] = field(default_factory=list)
    rewrites: list[str] = field(default_factory=list)
    transactional: bool = False

    @property
    def seconds(self) -> float | None:
        if self.start is None or self.end is None:
            return None
        return round(self.end - self.start, 4)


@dataclass
class MigrationResult:
    version: int
    name: str
    direction: str
    mode: str
    status: str = "not run"  # ok | failed | cancelled | not run
    start: float | None = None
    end: float | None = None
    statements: list[StatementResult] = field(default_factory=list)
    schema_before: dict | None = field(default=None, repr=False)
    schema_after: dict | None = field(default=None, repr=False)
    failure: dict | None = None
    left_dirty: bool = False


def _short(exc: Exception) -> str:
    s = str(exc).strip()
    return s.splitlines()[0][:400] if s else type(exc).__name__


def _strongest(locks: list[dict]) -> list[dict]:
    best: dict[str, str] = {}
    for lk in locks:
        rel, mode = lk["relation"], lk["mode"]
        if rel not in best or LOCK_STRENGTH.index(mode) > LOCK_STRENGTH.index(best[rel]):
            best[rel] = mode
    return [{"relation": r, "mode": m} for r, m in sorted(best.items())]


class Executor:
    def __init__(
        self,
        dsn: str,
        adapter: MigrationAdapter,
        clock: Clock,
        cancel: CancelToken,
        statement_timeout: float,
        lock_timeout: float | None,
        ignore_tables: tuple[str, ...],
        on_pid=None,
    ):
        self.dsn = dsn
        self.adapter = adapter
        self.clock = clock
        self.cancel = cancel
        self.statement_timeout = statement_timeout
        self.lock_timeout = lock_timeout
        self.ignore = ignore_tables
        self.conn: psycopg.Connection | None = None
        self.on_pid = on_pid
        self.last_results: list = []

    def connect(self) -> psycopg.Connection:
        self.conn = psycopg.connect(self.dsn, autocommit=True, application_name="lockdrill-migration", connect_timeout=5)
        self.conn.execute(f"SET statement_timeout = {int(self.statement_timeout * 1000)}")
        if self.lock_timeout is not None:
            self.conn.execute(f"SET lock_timeout = {int(self.lock_timeout * 1000)}")
        if self.on_pid:
            self.on_pid(self.conn.info.backend_pid)
        for q in self.adapter.tracking_sql():
            self.conn.execute(q)
        return self.conn

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:  # noqa: BLE001
                pass

    def _set_version(self, version: int | None, dirty: bool) -> None:
        assert self.conn is not None
        with self.conn.transaction():
            for q, params in self.adapter.set_version_sql(version, dirty):
                self.conn.execute(q, params)

    def run(self, plans: list[Plan], record_versions: bool = True, prev_versions: dict[int, int | None] | None = None) -> list[MigrationResult]:
        """Run plans in order and stop at the first failure.

        ``prev_versions`` maps a version to the version before it; a successful down
        migration records that version, like the framework would.
        """
        if self.conn is None:
            self.connect()
        conn = self.conn
        assert conn is not None
        results = []
        self.last_results = results
        stop = False
        for plan in plans:
            mr = MigrationResult(version=plan.migration.version, name=plan.migration.name, direction=plan.direction, mode=plan.mode)
            for u in plan.units:
                for s in u.statements:
                    mr.statements.append(StatementResult(index=s.index, sql=s.sql, transactional=u.transactional))
            results.append(mr)
            if stop:
                continue
            mr.schema_before = snapshot(conn, self.ignore)
            mr.start = self.clock.now()
            target_version = plan.migration.version if plan.direction == "up" else (prev_versions or {}).get(plan.migration.version)
            if record_versions:
                self._set_version(plan.migration.version, True)
            by_index = {r.index: r for r in mr.statements}
            failed = False
            for unit in plan.units:
                if failed:
                    break
                if unit.transactional:
                    conn.execute("BEGIN")
                for st in unit.statements:
                    r = by_index[st.index]
                    try:
                        self.cancel.check()
                    except Exception:
                        r.status = "cancelled"
                        failed = True
                        mr.status = "cancelled"
                        break
                    before_nodes = relfilenodes(conn)
                    r.start = self.clock.now()
                    try:
                        conn.execute(st.sql, prepare=False)
                        r.end = self.clock.now()
                        r.status = "ok"
                    except psycopg.errors.QueryCanceled as exc:
                        r.end = self.clock.now()
                        r.status = "cancelled" if self.cancel.cancelled else "timeout"
                        r.sqlstate, r.error = exc.sqlstate, _short(exc)
                        failed = True
                    except psycopg.errors.LockNotAvailable as exc:
                        r.end = self.clock.now()
                        r.status = "lock_timeout"
                        r.sqlstate, r.error = exc.sqlstate, _short(exc)
                        failed = True
                    except psycopg.Error as exc:
                        r.end = self.clock.now()
                        r.status = "error"
                        r.sqlstate, r.error = getattr(exc, "sqlstate", None), _short(exc)
                        failed = True
                    if failed:
                        mr.failure = {"statement": r.index, "status": r.status, "sqlstate": r.sqlstate, "error": r.error, "in_transaction": unit.transactional}
                        break
                    try:
                        if unit.transactional:
                            r.locks = _strongest([{"mode": m, "relation": rel} for m, rel in conn.execute(OWN_LOCKS_SQL).fetchall()])
                        after_nodes = relfilenodes(conn)
                        for name, (kind, node) in after_nodes.items():
                            if name in before_nodes and before_nodes[name][1] != node and kind in ("r", "m", "i"):
                                r.rewrites.append(name)
                    except psycopg.Error:
                        pass
                if unit.transactional:
                    if failed:
                        try:
                            conn.execute("ROLLBACK")
                        except psycopg.Error:
                            pass
                        for st in unit.statements:
                            r = by_index[st.index]
                            if r.status == "ok":
                                r.status = "rolled back"
                    else:
                        conn.execute("COMMIT")
                elif failed and conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                    # The file opened its own transaction and failed inside it.
                    try:
                        conn.execute("ROLLBACK")
                    except psycopg.Error:
                        pass
            mr.end = self.clock.now()
            if failed:
                if mr.status != "cancelled":
                    mr.status = "failed"
                mr.left_dirty = record_versions
                stop = True
            else:
                mr.status = "ok"
                if record_versions:
                    if target_version is None:
                        self._set_version(None, False)
                    else:
                        self._set_version(target_version, False)
            try:
                mr.schema_after = snapshot(conn, self.ignore)
            except psycopg.Error:
                pass
        return results


def wait_quiet(seconds: float, cancel: CancelToken) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        cancel.check()
        cancel.sleep(min(0.1, end - time.monotonic()))
