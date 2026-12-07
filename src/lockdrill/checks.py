"""Data invariants and application compatibility checks.

App checks come in two forms:
* a SQL file of named queries (``-- name: list-orders``), each run inside a
  transaction that is always rolled back, so writes never persist;
* a command (argv list, no shell) run with ``DATABASE_URL`` pointing at the
  rehearsal database; exit status 0 means the app version works.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import psycopg

from .config import AppConfig, InvariantConfig
from .errors import ConfigError

NAME_RE = re.compile(r"^\s*--\s*name:\s*(\S+)\s*$", re.M)


@dataclass
class CheckResult:
    kind: str  # invariant | app
    name: str
    phase: str  # before | after | after-failure
    status: str  # pass | fail | error | skipped
    app: str | None = None
    role: str | None = None
    detail: str | None = None
    sqlstate: str | None = None
    seconds: float = 0.0
    sql: str | None = None

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None}


def parse_named_queries(path: Path) -> list[tuple[str, str]]:
    text = path.read_text(encoding="utf-8")
    marks = list(NAME_RE.finditer(text))
    if not marks:
        raise ConfigError(f"{path}: no '-- name: <check>' headers found")
    out = []
    for i, m in enumerate(marks):
        body = text[m.end() : marks[i + 1].start() if i + 1 < len(marks) else len(text)].strip()
        if not body:
            raise ConfigError(f"{path}: check {m.group(1)!r} is empty")
        out.append((m.group(1), body))
    names = [n for n, _ in out]
    if len(names) != len(set(names)):
        raise ConfigError(f"{path}: duplicate check names")
    return out


def _norm(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return float(v)
    return v


def run_invariants(conn: psycopg.Connection, invariants: list[InvariantConfig], phase: str) -> list[CheckResult]:
    out = []
    for inv in invariants:
        if inv.when not in (phase, "both"):
            continue
        t0 = time.perf_counter()
        try:
            with conn.transaction(force_rollback=True):
                row = conn.execute(inv.sql).fetchone()
            got = row[0] if row else None
            ok = _norm(got) == _norm(inv.expect)
            out.append(CheckResult("invariant", inv.name, phase, "pass" if ok else "fail", detail=f"expected {inv.expect!r}, got {got!r}", seconds=round(time.perf_counter() - t0, 4), sql=inv.sql))
        except psycopg.Error as exc:
            out.append(CheckResult("invariant", inv.name, phase, "error", detail=str(exc).strip().splitlines()[0][:300], sqlstate=exc.sqlstate, seconds=round(time.perf_counter() - t0, 4), sql=inv.sql))
    return out


def run_app_sql(conn: psycopg.Connection, app: AppConfig, path: Path, phase: str) -> list[CheckResult]:
    out = []
    for name, body in parse_named_queries(path):
        t0 = time.perf_counter()
        try:
            with conn.transaction(force_rollback=True):
                conn.execute("SET LOCAL statement_timeout = 10000")
                conn.execute(body, prepare=False)
            out.append(CheckResult("app", name, phase, "pass", app=app.name, role=app.role, seconds=round(time.perf_counter() - t0, 4), sql=body))
        except psycopg.Error as exc:
            out.append(
                CheckResult(
                    "app", name, phase, "fail", app=app.name, role=app.role,
                    detail=str(exc).strip().splitlines()[0][:300], sqlstate=exc.sqlstate,
                    seconds=round(time.perf_counter() - t0, 4), sql=body,
                )
            )
    return out


def run_app_command(app: AppConfig, dsn: str, cwd: Path, phase: str, redact) -> CheckResult:
    env = dict(os.environ, DATABASE_URL=dsn, LOCKDRILL_PHASE=phase, LOCKDRILL_APP=app.name)
    t0 = time.perf_counter()
    try:
        argv = [sys.executable if a == "{python}" else a for a in (app.command or [])]
        cp = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=app.timeout)
    except FileNotFoundError as exc:
        return CheckResult("app", "command", phase, "error", app=app.name, role=app.role, detail=f"command not found: {exc.filename}")
    except subprocess.TimeoutExpired:
        return CheckResult("app", "command", phase, "error", app=app.name, role=app.role, detail=f"timed out after {app.timeout:.0f}s", seconds=app.timeout)
    tail = (cp.stdout + cp.stderr).strip()[-1500:]
    return CheckResult(
        "app", "command", phase, "pass" if cp.returncode == 0 else "fail",
        app=app.name, role=app.role, detail=redact.text(f"exit {cp.returncode}" + (f": {tail}" if tail else "")),
        seconds=round(time.perf_counter() - t0, 4),
    )


def run_apps(conn: psycopg.Connection, apps: list[AppConfig], dsn: str, root: Path, phase: str, redact, allow_commands: bool = True) -> list[CheckResult]:
    out: list[CheckResult] = []
    for app in apps:
        if app.checks:
            p = app.checks if app.checks.is_absolute() else root / app.checks
            out += run_app_sql(conn, app, p, phase)
        if app.command:
            if allow_commands:
                out.append(run_app_command(app, dsn, root, phase, redact))
            else:
                out.append(CheckResult("app", "command", phase, "skipped", app=app.name, role=app.role, detail="command checks disabled (--no-commands)"))
    return out


AUTO_SQL = """
SELECT 'invalid-index' AS kind, n.nspname || '.' || i.relname AS obj
FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_namespace n ON n.oid = i.relnamespace
WHERE NOT x.indisvalid AND n.nspname NOT IN ('pg_catalog','information_schema','pg_toast')
UNION ALL
SELECT 'not-validated-constraint', n.nspname || '.' || con.conname
FROM pg_constraint con JOIN pg_namespace n ON n.oid = con.connamespace
WHERE NOT con.convalidated AND n.nspname NOT IN ('pg_catalog','information_schema')
"""


def auto_checks(conn: psycopg.Connection) -> list[dict]:
    return [{"kind": k, "object": o} for k, o in conn.execute(AUTO_SQL).fetchall()]
