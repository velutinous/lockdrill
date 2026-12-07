"""Recovery rehearsal.

Three different recovery paths, each tested on its own fresh copy of the
baseline database (``CREATE DATABASE ... TEMPLATE``):

* ``transaction``: run each migration file inside BEGIN and ROLLBACK it. Proves
  the file is atomic: a failure part-way leaves nothing behind. Unsupported
  for files containing statements that cannot run in a transaction.
* ``down``: apply every up migration, then every down migration in reverse,
  and compare schema *and* data with the baseline. A down migration can
  restore structure but not dropped data, and Lockdrill reports that.
* ``restore``: take a pg_dump of the baseline, apply the migrations, then
  restore the dump into a new database and compare it with the baseline.

A path is reported as passed, partial, failed or unsupported, never assumed.
"""

from __future__ import annotations

import time

import psycopg
from psycopg import sql

from .adapters import Plan
from .errors import ProvisionError
from .executor import Executor
from .snapshot import compare_data, data_checksums, diff, snapshot
from .sqlsplit import non_transactional_reason


def create_copy(admin: psycopg.Connection, name: str, template: str) -> None:
    admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
    admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(sql.Identifier(name), sql.Identifier(template)))


def drop_db(admin: psycopg.Connection, name: str) -> None:
    try:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
    except psycopg.Error:
        pass


def _transactional_blocker(plan: Plan) -> str | None:
    for u in plan.units:
        for s in u.statements:
            if s.is_transaction_control:
                return "the file manages its own BEGIN/COMMIT"
            if s.kind == "CallStmt":
                return "CALL runs a procedure that may COMMIT internally (for example a batched backfill)"
            r = non_transactional_reason(s)
            if r:
                return r
    if not plan.units or not plan.units[0].transactional and len(plan.statements) > 1:
        return "the framework does not run this file in a single transaction"
    return None


def rehearse_transaction(ctx, plans: list[Plan]) -> dict:
    name = ctx.server.db_name("rec_tx")
    create_copy(ctx.admin, name, ctx.base_db)
    steps = []
    status = "passed"
    t0 = time.monotonic()
    try:
        with psycopg.connect(ctx.server.dsn(name), autocommit=True, connect_timeout=5) as conn:
            conn.execute(f"SET statement_timeout = {int(ctx.statement_timeout * 1000)}")
            for plan in plans:
                ctx.cancel.check()
                blocker = _transactional_blocker(plan)
                step = {"migration": plan.migration.label}
                schema_before = snapshot(conn, ctx.ignore)
                data_before = data_checksums(conn, ctx.ignore)
                if blocker:
                    step.update(status="unsupported", detail=f"Transactional rollback cannot cover this file: {blocker}.")
                    steps.append(step)
                    status = "partial" if status == "passed" else status
                    # Apply it normally so later files can still be tested.
                    try:
                        for s in plan.statements:
                            conn.execute(s.sql, prepare=False)
                    except psycopg.Error as exc:
                        steps.append({"migration": plan.migration.label, "status": "stopped", "detail": f"the file fails when applied ({str(exc).strip().splitlines()[0][:200]}), later files, if any, were not tested"})
                        break
                    continue
                error = None
                conn.execute("BEGIN")
                try:
                    for s in plan.statements:
                        conn.execute(s.sql, prepare=False)
                except psycopg.Error as exc:
                    error = str(exc).strip().splitlines()[0][:200]
                conn.execute("ROLLBACK")
                schema_after = snapshot(conn, ctx.ignore)
                data_after = data_checksums(conn, ctx.ignore)
                sd = diff(schema_before, schema_after)
                dd = compare_data(data_before, data_after)
                ok = sd["equal"] and not dd
                step.update(
                    status="passed" if ok else "failed",
                    detail=(
                        ("The file failed inside its transaction (" + error + ") and " if error else "Ran the file inside BEGIN, then ROLLBACK: ")
                        + ("schema and data are identical to before." if ok else "the database differs from before the rollback.")
                    ),
                    schema_diff=sd if not sd["equal"] else None,
                    data_diff=dd or None,
                )
                steps.append(step)
                if not ok:
                    status = "failed"
                # Apply for real (committed) so the next file starts from the right state.
                try:
                    with conn.transaction():
                        for s in plan.statements:
                            conn.execute(s.sql, prepare=False)
                except psycopg.Error as exc:
                    steps.append({"migration": plan.migration.label, "status": "stopped", "detail": f"the file fails when applied ({str(exc).strip().splitlines()[0][:200]}), later files, if any, were not tested"})
                    break
    finally:
        drop_db(ctx.admin, name)
    kinds = {st["status"] for st in steps}
    if "failed" in kinds:
        status = "failed"
    elif "passed" in kinds:
        status = "partial" if kinds - {"passed"} else "passed"
    else:
        status = "unsupported"
    return {"path": "transaction", "status": status, "seconds": round(time.monotonic() - t0, 3), "steps": steps}


def rehearse_down(ctx, plans: list[Plan], adapter, prev_versions: dict) -> dict:
    name = ctx.server.db_name("rec_down")
    t0 = time.monotonic()
    missing = [p.migration.label for p in plans if p.migration.down_path is None]
    if missing:
        return {
            "path": "down",
            "status": "unsupported",
            "seconds": 0.0,
            "detail": "No down migration for " + ", ".join(missing) + ". Recovery would need a restore or a new forward fix.",
            "steps": [],
        }
    create_copy(ctx.admin, name, ctx.base_db)
    try:
        ex = Executor(ctx.server.dsn(name), adapter, ctx.clock, ctx.cancel, ctx.statement_timeout, None, ctx.ignore)
        try:
            ups = ex.run(plans)
            if any(r.status != "ok" for r in ups):
                bad = next(r for r in ups if r.status != "ok")
                return {"path": "down", "status": "inconclusive", "seconds": round(time.monotonic() - t0, 3), "detail": f"Up migration {bad.version}_{bad.name} failed, so the full down sequence was not rehearsed here (see failure recovery).", "steps": []}
            downs = [adapter.plan(p.migration, "down") for p in reversed(plans)]
            res = ex.run(downs, prev_versions=prev_versions)
            assert ex.conn is not None
            schema_now = snapshot(ex.conn, ctx.ignore)
            data_now = data_checksums(ex.conn, ctx.ignore)
            version = ex.conn.execute(adapter.read_version_sql()).fetchone()
        finally:
            ex.close()
    finally:
        drop_db(ctx.admin, name)
    steps = [{"migration": f"{r.version}_{r.name}.down", "status": "passed" if r.status == "ok" else r.status, "seconds": (r.end - r.start) if r.start is not None and r.end is not None else None, "error": (r.failure or {}).get("error")} for r in res]
    if any(r.status != "ok" for r in res):
        return {"path": "down", "status": "failed", "seconds": round(time.monotonic() - t0, 3), "detail": "A down migration failed.", "steps": steps}
    sd = diff(ctx.base_schema, schema_now)
    dd = compare_data(ctx.base_data, data_now)
    if sd["equal"] and not dd:
        status, detail = "passed", "All down migrations ran; schema and data match the baseline exactly."
    elif sd["equal"]:
        status, detail = "partial", f"Schema matches the baseline but data differs in {len(dd)} table(s): a down migration recreates structure, not lost values."
    else:
        status, detail = "failed", "After the down migrations the schema still differs from the baseline."
    return {
        "path": "down",
        "status": status,
        "seconds": round(time.monotonic() - t0, 3),
        "detail": detail,
        "steps": steps,
        "schema_diff": None if sd["equal"] else sd,
        "data_diff": dd or None,
        "recorded_version": list(version) if version else None,
    }


def _major(text: str) -> int | None:
    import re

    m = re.search(r"(\d+)(?:\.\d+)?", text)
    return int(m.group(1)) if m else None


def rehearse_restore(ctx, plans: list[Plan], adapter) -> dict:
    t0 = time.monotonic()
    work = ctx.server.db_name("rec_restore")
    target = ctx.server.db_name("rec_restored")
    dump_path = f"/tmp/lockdrill-{ctx.server.run_id}.dump"
    if ctx.server.kind == "dsn":
        import tempfile

        dump_path = tempfile.mktemp(prefix="lockdrill-", suffix=".dump")
    try:
        try:
            v = ctx.server.exec_tool(["pg_dump", "--version"], timeout=30)
        except (ProvisionError, FileNotFoundError) as exc:
            return {"path": "restore", "status": "unsupported", "seconds": 0.0, "detail": f"pg_dump is not available: {exc}", "steps": []}
        tool_major = _major(v.stdout.decode(errors="replace"))
        if tool_major is not None and ctx.server_major and tool_major < ctx.server_major:
            return {"path": "restore", "status": "unsupported", "seconds": 0.0, "detail": f"pg_dump {tool_major} cannot dump a PostgreSQL {ctx.server_major} server", "steps": []}
        create_copy(ctx.admin, work, ctx.base_db)
        steps = []
        t = time.monotonic()
        cp = ctx.server.exec_tool(["pg_dump", "-Fc", "-f", dump_path, *ctx.server.tool_conn_args(work)], timeout=ctx.statement_timeout)
        if cp.returncode != 0:
            return {"path": "restore", "status": "failed", "seconds": round(time.monotonic() - t0, 3), "detail": "pg_dump failed: " + ctx.redact.text(cp.stderr.decode(errors="replace")[-300:]), "steps": []}
        steps.append({"step": "pg_dump -Fc of the pre-migration database", "status": "passed", "seconds": round(time.monotonic() - t, 3)})
        ex = Executor(ctx.server.dsn(work), adapter, ctx.clock, ctx.cancel, ctx.statement_timeout, None, ctx.ignore)
        try:
            ups = ex.run(plans)
        finally:
            ex.close()
        applied = sum(1 for r in ups if r.status == "ok")
        steps.append({"step": f"apply migrations ({applied}/{len(plans)} succeeded)", "status": "passed" if applied == len(plans) else "failed-as-in-rehearsal"})
        t = time.monotonic()
        create_db = sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target))
        drop_db(ctx.admin, target)
        ctx.admin.execute(create_db)
        cp = ctx.server.exec_tool(["pg_restore", "--exit-on-error", "--no-owner", *ctx.server.tool_conn_args(target), dump_path], timeout=ctx.statement_timeout)
        if cp.returncode != 0:
            steps.append({"step": "pg_restore into a new database", "status": "failed", "detail": ctx.redact.text(cp.stderr.decode(errors="replace")[-300:])})
            return {"path": "restore", "status": "failed", "seconds": round(time.monotonic() - t0, 3), "detail": "pg_restore failed.", "steps": steps}
        steps.append({"step": "pg_restore into a new database", "status": "passed", "seconds": round(time.monotonic() - t, 3)})
        with psycopg.connect(ctx.server.dsn(target), connect_timeout=5) as c:
            sd = diff(ctx.base_schema, snapshot(c, ctx.ignore))
            dd = compare_data(ctx.base_data, data_checksums(c, ctx.ignore))
        ok = sd["equal"] and not dd
        return {
            "path": "restore",
            "status": "passed" if ok else "failed",
            "seconds": round(time.monotonic() - t0, 3),
            "detail": (
                "The restored database matches the pre-migration baseline (schema and every row)."
                if ok
                else "The restored database differs from the baseline."
            )
            + " Restore time here reflects the synthetic dataset size only.",
            "steps": steps,
            "schema_diff": None if sd["equal"] else sd,
            "data_diff": dd or None,
        }
    finally:
        drop_db(ctx.admin, work)
        drop_db(ctx.admin, target)
        try:
            if ctx.server.kind == "docker":
                ctx.server.exec_tool(["rm", "-f", dump_path], timeout=30)
            else:
                import os

                if os.path.exists(dump_path):
                    os.unlink(dump_path)
        except Exception:  # noqa: BLE001
            pass
