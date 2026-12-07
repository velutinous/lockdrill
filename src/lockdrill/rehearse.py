"""The rehearsal pipeline.

provision -> baseline schema -> synthetic data -> template copy -> checks before ->
workload + lock observer -> migration -> cooldown -> checks after ->
failure recovery -> recovery paths -> report -> teardown

Everything after provisioning runs inside try/finally so the disposable server
is always removed, including on Ctrl-C and when limits.total_timeout passes.
"""

from __future__ import annotations

import platform
import secrets
import time
from pathlib import Path
from typing import Callable

import psycopg
from psycopg import sql

from . import __version__
from .adapters import get_adapter
from .checks import auto_checks, run_apps, run_invariants
from .config import LabConfig
from .datagen import load_dataset
from .errors import Cancelled, ConfigError, DeadlineExceeded, LockdrillError
from .executor import Executor, wait_quiet
from .observer import LockObserver
from .provision import DockerServer, ExistingServer
from .recovery import create_copy, rehearse_down, rehearse_restore, rehearse_transaction
from .redact import Redactor
from .rules import lint_plans
from .runtime import CancelToken, Clock
from .snapshot import data_checksums, diff, snapshot
from .sqlsplit import split_sql
from .workload import Workload, collect_ref_keys

SETTINGS = (
    "server_version",
    "shared_buffers",
    "work_mem",
    "maintenance_work_mem",
    "max_wal_size",
    "checkpoint_timeout",
    "synchronous_commit",
    "fsync",
    "full_page_writes",
    "wal_level",
    "max_parallel_maintenance_workers",
    "effective_io_concurrency",
    "autovacuum",
    "default_transaction_isolation",
    "lock_timeout",
    "statement_timeout",
    "deadlock_timeout",
    "max_connections",
)


class Ctx:
    """Shared state handed to recovery functions."""

    def __init__(self, **kw):
        self.__dict__.update(kw)


def _phase(phases: list, name: str, clock: Clock, log: Callable[[str], None]):
    class _P:
        def __enter__(self):
            self.t = clock.now()
            log(f"• {name}")
            return self

        def __exit__(self, et, ev, tb):
            phases.append({"phase": name, "start": self.t, "end": clock.now(), "status": "ok" if et is None else "interrupted" if et in (Cancelled, DeadlineExceeded) else "error"})
            return False

    return _P()


def plan_lab(cfg: LabConfig):
    adapter = get_adapter(cfg.migrations.framework, cfg.migrations.options)
    migrations = adapter.discover(cfg.path(cfg.migrations.dir))
    cur, tgt = cfg.migrations.current, cfg.migrations.target
    baseline = [m for m in migrations if cur is not None and m.version <= cur]
    pending = [m for m in migrations if (cur is None or m.version > cur) and (tgt is None or m.version <= tgt)]
    if not pending:
        raise ConfigError("no pending migrations to rehearse (check migrations.current / migrations.target)")
    plans = [adapter.plan(m) for m in pending]
    prev: dict[int, int | None] = {}
    last = cur
    for m in pending:
        prev[m.version] = last
        last = m.version
    return adapter, baseline, pending, plans, prev


def run_rehearsal(
    cfg: LabConfig,
    *,
    keep: bool = False,
    allow_commands: bool = True,
    allow_other_databases: bool = False,
    dsn: str | None = None,
    log: Callable[[str], None] = print,
    cancel: CancelToken | None = None,
) -> dict:
    run_id = secrets.token_hex(4)
    clock = Clock()
    cancel = cancel or CancelToken(cfg.limits.total_timeout)
    redact = Redactor(patterns=cfg.redaction.patterns, sql_literals=cfg.redaction.sql_literals)
    adapter, baseline_migs, pending, plans, prev_versions = plan_lab(cfg)
    ignore = tuple(t for t in (getattr(adapter, "table", None),) if t)
    static = lint_plans(plans, preset_lock_timeout=cfg.limits.lock_timeout is not None)

    data: dict = {
        "tool": {"name": "lockdrill", "version": __version__},
        "run_id": run_id,
        "lab": cfg.name,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock.wall0)),
        "status": "running",
        "phases": [],
        "static": [f.to_dict() for f in static],
        "plans": [{"migration": p.migration.label, "mode": p.mode, "statements": len(p.statements), "has_down": p.migration.down_path is not None} for p in plans],
        "config": {
            "framework": cfg.migrations.framework,
            "current": cfg.migrations.current,
            "target": cfg.migrations.target,
            "limits": dict(cfg.limits.__dict__),
            "workload": {
                "clients": cfg.workload.clients,
                "warmup": cfg.workload.warmup,
                "cooldown": cfg.workload.cooldown,
                "statement_timeout": cfg.workload.statement_timeout,
                "think_time": cfg.workload.think_time,
                "operations": [{"name": o.name, "kind": o.kind, "weight": o.weight, "hold": o.hold, "sql": o.sql} for o in cfg.workload.operations],
            },
            "recovery": cfg.recovery,
        },
        "host": {"platform": platform.platform(), "python": platform.python_version(), "cpus": __import__("os").cpu_count()},
    }
    phases = data["phases"]

    if dsn or cfg.postgres.dsn_env:
        import os

        value = dsn or os.environ.get(cfg.postgres.dsn_env or "", "")
        if not value:
            raise ConfigError(f"postgres.dsn_env is set but ${cfg.postgres.dsn_env} is empty")
        server = ExistingServer(run_id, value, allow_other_databases=allow_other_databases)
    else:
        server = DockerServer(run_id, cfg.postgres.image, cfg.postgres.settings, cfg.postgres.memory, cfg.postgres.cpus, cfg.postgres.startup_timeout)

    admin = None
    workload = observer = executor = None
    try:
        with _phase(phases, "provision disposable PostgreSQL", clock, log):
            cancel.on_cancel(lambda: None)
            server.start()
            for s in server.secrets:
                redact.add_secret(s)
            admin = psycopg.connect(server.dsn("postgres"), autocommit=True, connect_timeout=5)
            env = {"server": server.describe()}
            env["version"] = admin.execute("SELECT version()").fetchone()[0]
            env["server_version_num"] = int(admin.execute("SHOW server_version_num").fetchone()[0])
            env["settings"] = {name: admin.execute(sql.SQL("SHOW {}").format(sql.Identifier(name))).fetchone()[0] for name in SETTINGS}
            env["custom_settings"] = cfg.postgres.settings
            data["environment"] = env
            server_major = env["server_version_num"] // 10000
            log(f"  {env['version'].split(',')[0]} ({server.describe()['provisioner']})")

        base = server.db_name("base")
        with _phase(phases, "baseline schema", clock, log):
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(base)))
            with psycopg.connect(server.dsn(base), autocommit=True, connect_timeout=5) as c:
                if cfg.schema:
                    path = cfg.path(cfg.schema)
                    if not path.is_file():
                        raise ConfigError(f"schema file not found: {path}")
                    for st in split_sql(path.read_text(encoding="utf-8"), str(path)):
                        cancel.check()
                        c.execute(st.sql, prepare=False)
            bex = Executor(server.dsn(base), adapter, clock, cancel, cfg.limits.statement_timeout, None, ignore)
            try:
                bex.connect()
                if baseline_migs:
                    res = bex.run([adapter.plan(m) for m in baseline_migs])
                    bad = [r for r in res if r.status != "ok"]
                    if bad:
                        raise ConfigError(f"baseline migration {bad[0].version}_{bad[0].name} failed: {(bad[0].failure or {}).get('error')}")
                elif cfg.migrations.current is not None:
                    bex._set_version(cfg.migrations.current, False)
            finally:
                bex.close()

        with _phase(phases, "synthetic data", clock, log):
            with psycopg.connect(server.dsn(base), connect_timeout=5) as c:
                data["dataset"] = load_dataset(c, cfg.dataset, cancel)
            with psycopg.connect(server.dsn(base), autocommit=True, connect_timeout=5) as c:
                c.execute("VACUUM ANALYZE")
                sizes = c.execute(
                    "SELECT c.relname, pg_total_relation_size(c.oid) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE c.relkind='r' AND n.nspname NOT IN ('pg_catalog','information_schema') ORDER BY 2 DESC"
                ).fetchall()
                data["dataset"]["table_bytes"] = {k: v for k, v in sizes}
                data["dataset"]["database_bytes"] = c.execute("SELECT pg_database_size(current_database())").fetchone()[0]
                base_schema = snapshot(c, ignore)
                base_data = data_checksums(c, ignore) if cfg.recovery else {}
            rows = sum(t["rows"] for t in data["dataset"]["tables"].values())
            log(f"  {rows:,} rows, fingerprint {data['dataset']['fingerprint']}")

        run_db = server.db_name("run")
        create_copy(admin, run_db, base)
        run_dsn = server.dsn(run_db)

        with _phase(phases, "checks before migration", clock, log):
            with psycopg.connect(run_dsn, autocommit=True, connect_timeout=5) as c:
                before_checks = run_invariants(c, cfg.invariants, "before") + run_apps(c, cfg.apps, run_dsn, cfg.root, "before", redact, allow_commands)
                keys = collect_ref_keys(c, cfg.workload)

        observer = LockObserver(run_dsn, clock, cancel, cfg.limits.sample_interval)
        observer.start()
        workload = Workload(cfg.workload, run_dsn, clock, cancel, keys)

        def _interrupt():
            pids = list(workload.pids.values()) if workload else []
            if observer.migration_pid:
                pids.append(observer.migration_pid)
            workload.interrupt()
            observer.cancel_backends(pids)

        cancel.on_cancel(_interrupt)
        mig_window = {}
        results = []
        try:
            with _phase(phases, "workload warm-up", clock, log):
                workload.start()
                wait_quiet(cfg.workload.warmup if cfg.workload.clients else 0, cancel)
            with _phase(phases, "migration under workload", clock, log):
                def set_pid(pid):
                    observer.migration_pid = pid

                executor = Executor(run_dsn, adapter, clock, cancel, cfg.limits.statement_timeout, cfg.limits.lock_timeout, ignore, on_pid=set_pid)
                executor.connect()
                mig_window["start"] = clock.now()
                results = executor.run(plans, prev_versions=prev_versions)
                mig_window["end"] = clock.now()
                for r in results:
                    log(f"  {r.version}_{r.name}: {r.status}" + (f" ({(r.failure or {}).get('error')})" if r.failure else ""))
            with _phase(phases, "workload cool-down", clock, log):
                wait_quiet(cfg.workload.cooldown if cfg.workload.clients else 0, cancel)
        finally:
            workload.interrupt()
            observer.cancel_backends(list(workload.pids.values()))
            workload.join(cfg.workload.statement_timeout + 5)
            observer.finish()
            if executor is not None and not results and executor.last_results:
                results = executor.last_results
            data["migration_window"] = mig_window
            data["migrations"] = [_result_dict(r, redact) for r in results]
            data["workload"] = {"results": [r.__dict__ for r in workload.results], "client_errors": workload.errors[:20]}
            data["observer"] = {
                "interval": cfg.limits.sample_interval,
                "samples": observer.samples,
                "max_sample_ms": round(observer.max_sample_ms, 2),
                "errors": observer.errors,
                "waits": [dict(iv.data, start=iv.start, end=iv.end) for iv in observer.waits],
                "held": [dict(iv.data, start=iv.start, end=iv.end) for iv in observer.held],
            }

        with _phase(phases, "checks after migration", clock, log):
            with psycopg.connect(run_dsn, autocommit=True, connect_timeout=5) as c:
                after_checks = run_invariants(c, cfg.invariants, "after") + run_apps(c, cfg.apps, run_dsn, cfg.root, "after", redact, allow_commands)
                data["auto_checks"] = auto_checks(c)
                v = c.execute(adapter.read_version_sql()).fetchone()
                data["final_version"] = {"version": v[0], "dirty": v[1]} if v else None
        data["checks"] = [r.to_dict() for r in before_checks + after_checks]

        failed = next((r for r in results if r.status == "failed"), None)
        if failed is not None:
            with _phase(phases, "failure recovery", clock, log):
                data["failure_recovery"] = _failure_recovery(failed, run_dsn, adapter, plans, prev_versions, clock, cancel, cfg, ignore)
                log(f"  {data['failure_recovery']['status']}: {data['failure_recovery']['summary']}")

        ctx = Ctx(
            server=server, admin=admin, base_db=base, base_schema=base_schema, base_data=base_data, ignore=ignore,
            clock=clock, cancel=cancel, statement_timeout=cfg.limits.statement_timeout, redact=redact, server_major=server_major,
        )
        data["recovery"] = []
        for path in cfg.recovery:
            with _phase(phases, f"recovery rehearsal: {path}", clock, log):
                cancel.check()
                if path == "transaction":
                    r = rehearse_transaction(ctx, plans)
                elif path == "down":
                    r = rehearse_down(ctx, plans, adapter, prev_versions)
                else:
                    r = rehearse_restore(ctx, plans, adapter)
                data["recovery"].append(r)
                log(f"  {path}: {r['status']}")
        data["status"] = "complete"
    except (Cancelled, DeadlineExceeded) as exc:
        data["status"] = "cancelled" if isinstance(exc, Cancelled) else "timed out"
        data["error"] = str(exc)
        log(f"! {exc}")
    except LockdrillError as exc:
        data["status"] = "error"
        data["error"] = redact.text(str(exc))
        data["error_type"] = type(exc).__name__
        log(f"! {data['error']}")
    except psycopg.Error as exc:
        data["status"] = "error"
        data["error"] = redact.text(str(exc).strip()[:500])
        data["error_type"] = "DatabaseError"
        log(f"! database error: {data['error']}")
    finally:
        if workload is not None:
            workload.interrupt()
        if observer is not None and observer.thread.is_alive():
            observer.finish()
        if executor is not None:
            executor.close()
        if admin is not None:
            try:
                admin.close()
            except Exception:  # noqa: BLE001
                pass
        if keep and server.kind == "docker" and getattr(server, "started", False):
            data["kept"] = {"container": server.container, "note": "kept with --keep; remove with `lockdrill cleanup`"}
            log(f"  kept container {server.container} (lockdrill cleanup removes it)")
        else:
            t = time.monotonic()
            server.teardown()
            phases.append({"phase": "teardown", "start": clock.now(), "end": clock.now() + round(time.monotonic() - t, 3), "status": "ok"})
        cancel.close()
        data["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        data["duration"] = clock.now()
    return redact.tree(data)


def _result_dict(r, redact) -> dict:
    return {
        "version": r.version,
        "name": r.name,
        "direction": r.direction,
        "mode": r.mode,
        "status": r.status,
        "start": r.start,
        "end": r.end,
        "failure": r.failure,
        "left_dirty": r.left_dirty,
        "schema_diff": diff(r.schema_before, r.schema_after) if r.schema_before is not None and r.schema_after is not None else None,
        "statements": [
            {
                "index": s.index,
                "sql": s.sql,
                "start": s.start,
                "end": s.end,
                "seconds": s.seconds,
                "status": s.status,
                "sqlstate": s.sqlstate,
                "error": s.error,
                "locks": s.locks,
                "rewrites": s.rewrites,
                "transactional": s.transactional,
            }
            for s in r.statements
        ],
    }


def _failure_recovery(failed, run_dsn, adapter, plans, prev_versions, clock, cancel, cfg, ignore) -> dict:
    """What state did the failure leave, and does the documented recovery path work?"""
    leftover = diff(failed.schema_before, failed.schema_after) if failed.schema_before is not None and failed.schema_after is not None else None
    prev = prev_versions.get(failed.version)
    fs = failed.failure or {}
    out: dict = {
        "migration": f"{failed.version}_{failed.name}",
        "error": fs.get("error"),
        "sqlstate": fs.get("sqlstate"),
        "in_transaction": fs.get("in_transaction"),
        "leftover": leftover,
        "framework_state": f"version {failed.version} recorded as dirty" if failed.left_dirty else None,
        "steps": [],
    }
    if fs.get("in_transaction") and leftover and leftover["equal"]:
        out.update(
            status="passed",
            path="transactional rollback",
            summary="The failed file ran in one transaction; PostgreSQL rolled it back and the schema is identical to before the migration.",
            operator_steps=[
                f"migrate force {prev if prev is not None else '<previous version>'}  # clear the dirty flag; nothing else to undo",
                "fix the migration and deploy again",
            ],
        )
        return out
    plan = next(p for p in plans if p.migration.version == failed.version)
    if plan.migration.down_path is None:
        out.update(
            status="unsupported",
            path="none rehearsed",
            summary="The failure left partial changes and there is no down migration for this version: recover with a restore or a hand-written fix.",
            operator_steps=["inspect the leftover objects listed above", "restore from backup or write a corrective migration"],
        )
        return out
    ex = Executor(run_dsn, adapter, clock, cancel, cfg.limits.statement_timeout, None, ignore)
    try:
        res = ex.run([adapter.plan(plan.migration, "down")], prev_versions=prev_versions)
        assert ex.conn is not None
        now = snapshot(ex.conn, ignore)
        v = ex.conn.execute(adapter.read_version_sql()).fetchone()
    finally:
        ex.close()
    r = res[0]
    after = diff(failed.schema_before, now)
    out["steps"] = [_result_dict(r, Redactor())]
    out["recorded_version"] = list(v) if v else None
    if r.status == "ok" and after["equal"]:
        out.update(
            status="passed",
            path="down migration from the failed state",
            summary=f"Ran {failed.version}_{failed.name}.down.sql against the partially-applied state; the schema now matches the state before the migration.",
            operator_steps=[
                f"run the statements of {failed.version}_{failed.name}.down.sql",
                f"migrate force {prev if prev is not None else '<previous version>'}",
                "fix the cause (shown in the error above) and deploy again",
            ],
        )
    elif r.status == "ok":
        out.update(status="failed", path="down migration from the failed state", summary="The down migration ran but the schema still differs from before the migration.", remaining=after)
    else:
        out.update(
            status="failed",
            path="down migration from the failed state",
            summary=f"The down migration itself failed on the partial state: {(r.failure or {}).get('error')}. Make it tolerate partial application (IF EXISTS).",
        )
    return out


def lint_lab(cfg: LabConfig) -> list:
    _, _, _, plans, _ = plan_lab(cfg)
    return lint_plans(plans, preset_lock_timeout=cfg.limits.lock_timeout is not None)


def default_out_dir(cfg: LabConfig, run_id: str) -> Path:
    return cfg.root / "lockdrill-runs" / run_id
