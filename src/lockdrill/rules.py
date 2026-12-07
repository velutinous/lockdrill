"""Static risk rules for PostgreSQL migrations.

Every rule works on the parsed statement (libpg_query AST via pglast), never on
regular expressions over SQL text. Rules report *risk indicators*: they say
what PostgreSQL is documented to do, not what happened. Lockdrill's rehearsal
then records what actually happened on the disposable database.

Lock modes follow the PostgreSQL documentation for ALTER TABLE, CREATE INDEX
and explicit locking: https://www.postgresql.org/docs/current/explicit-locking.html
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Iterable

from .adapters import Plan
from .sqlsplit import Statement

DOCS = {
    "alter": "https://www.postgresql.org/docs/current/sql-altertable.html",
    "index": "https://www.postgresql.org/docs/current/sql-createindex.html#SQL-CREATEINDEX-CONCURRENTLY",
    "locks": "https://www.postgresql.org/docs/current/explicit-locking.html",
    "lock_timeout": "https://www.postgresql.org/docs/current/runtime-config-client.html#GUC-LOCK-TIMEOUT",
    "vacuum": "https://www.postgresql.org/docs/current/sql-vacuum.html",
    "matview": "https://www.postgresql.org/docs/current/sql-refreshmaterializedview.html",
    "update": "https://www.postgresql.org/docs/current/sql-update.html",
}

# Functions PostgreSQL marks volatile that commonly appear as column defaults.
# A volatile default forces a table rewrite when the column is added.
VOLATILE_DEFAULTS = {
    "random",
    "gen_random_uuid",
    "uuid_generate_v1",
    "uuid_generate_v4",
    "uuidv4",
    "uuidv7",
    "clock_timestamp",
    "timeofday",
    "nextval",
    "statement_timestamp",
}
SERIAL_TYPES = {"serial", "serial4", "bigserial", "serial8", "smallserial", "serial2"}

SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}


@dataclass
class Finding:
    rule: str
    severity: str
    title: str
    detail: str
    migration: str = ""
    statement: int | None = None
    sql: str = ""
    table: str | None = None
    lock: str | None = None
    safer: str | None = None
    docs: str | None = None
    tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


RULES = {
    "LD001": ("high", "CREATE INDEX without CONCURRENTLY blocks writes"),
    "LD002": ("high", "ADD COLUMN with a volatile default rewrites the table"),
    "LD003": ("high", "ALTER COLUMN TYPE can rewrite the table under ACCESS EXCLUSIVE"),
    "LD004": ("medium", "SET NOT NULL scans the table under ACCESS EXCLUSIVE"),
    "LD005": ("medium", "Foreign key validated while locking both tables"),
    "LD006": ("medium", "CHECK constraint validated under ACCESS EXCLUSIVE"),
    "LD007": ("high", "UNIQUE/PRIMARY KEY constraint builds its index under ACCESS EXCLUSIVE"),
    "LD008": ("high", "Rename breaks the previous application version"),
    "LD009": ("high", "Drop removes data and breaks the previous application version"),
    "LD010": ("medium", "Strong lock requested without lock_timeout"),
    "LD011": ("high", "Statement cannot run in this migration's transaction"),
    "LD012": ("high", "VACUUM FULL / CLUSTER rewrites the table under ACCESS EXCLUSIVE"),
    "LD013": ("high", "ADD COLUMN NOT NULL without a default fails on a non-empty table"),
    "LD014": ("medium", "Unbatched UPDATE/DELETE of a whole table"),
    "LD015": ("medium", "REFRESH MATERIALIZED VIEW without CONCURRENTLY blocks reads"),
    "LD101": ("medium", "x-multi-statement splits this statement"),
}


def _relname(rv) -> str | None:
    if rv is None:
        return None
    schema = getattr(rv, "schemaname", None)
    name = getattr(rv, "relname", None)
    return f"{schema}.{name}" if schema else name


def _strval(node) -> str:
    return getattr(node, "sval", None) or getattr(node, "str", "") or ""


def _type_name(type_node) -> str:
    names = getattr(type_node, "names", None) or ()
    return _strval(names[-1]).lower() if names else ""


def _func_names(expr) -> Iterable[str]:
    """Yield every function name called anywhere inside an expression node."""
    from pglast import ast

    stack = [expr]
    while stack:
        n = stack.pop()
        if n is None:
            continue
        if isinstance(n, (list, tuple)):
            stack.extend(n)
            continue
        if isinstance(n, ast.FuncCall):
            names = n.funcname or ()
            if names:
                yield _strval(names[-1]).lower()
            stack.extend(n.args or ())
            continue
        if isinstance(n, ast.Node):
            for attr in n:
                v = getattr(n, attr, None)
                if isinstance(v, (ast.Node, list, tuple)):
                    stack.append(v)


STRONG_LOCKS = {"ACCESS EXCLUSIVE", "SHARE ROW EXCLUSIVE", "SHARE", "EXCLUSIVE"}


class _Ctx:
    def __init__(self, created: set[str], lock_timeout_set: bool):
        self.created = created
        self.lock_timeout_set = lock_timeout_set


def _alter_cmd_lock(subtype_name: str, cmd) -> str:
    if subtype_name in ("AT_ValidateConstraint", "AT_SetStatistics", "AT_ClusterOn", "AT_SetRelOptions"):
        return "SHARE UPDATE EXCLUSIVE"
    if subtype_name == "AT_AddConstraint":
        con = cmd.def_
        if con is not None and con.contype.name == "CONSTR_FOREIGN":
            return "SHARE ROW EXCLUSIVE"
    return "ACCESS EXCLUSIVE"


def check_statement(stmt: Statement, ctx: _Ctx, migration: str) -> list[Finding]:
    from pglast import ast

    n = stmt.node
    out: list[Finding] = []

    def add(rule: str, detail: str, table=None, lock=None, safer=None, docs=None, tags=()):
        sev, title = RULES[rule]
        out.append(
            Finding(
                rule=rule,
                severity=sev,
                title=title,
                detail=detail,
                migration=migration,
                statement=stmt.index,
                sql=stmt.sql,
                table=table,
                lock=lock,
                safer=safer,
                docs=docs,
                tags=list(tags),
            )
        )

    strongest_lock: str | None = None
    target: str | None = None

    if isinstance(n, ast.VariableSetStmt) and (n.name or "").lower() == "lock_timeout":
        ctx.lock_timeout_set = True
        return out

    if isinstance(n, ast.CreateStmt):
        ctx.created.add(_relname(n.relation) or "")
        return out

    if isinstance(n, ast.IndexStmt):
        target = _relname(n.relation)
        if not n.concurrent and target not in ctx.created:
            strongest_lock = "SHARE"
            add(
                "LD001",
                f"CREATE INDEX takes a SHARE lock on {target}: reads continue but INSERT, UPDATE and DELETE wait until the whole index is built.",
                table=target,
                lock="SHARE",
                safer="CREATE INDEX CONCURRENTLY in a migration file of its own (it cannot run inside a transaction). Check for an INVALID index if it fails.",
                docs=DOCS["index"],
                tags=["locking"],
            )

    elif isinstance(n, ast.AlterTableStmt):
        target = _relname(n.relation)
        existing = target not in ctx.created
        for cmd in n.cmds or ():
            st = cmd.subtype.name
            lock = _alter_cmd_lock(st, cmd)
            if existing and (strongest_lock is None or lock == "ACCESS EXCLUSIVE"):
                strongest_lock = lock
            if not existing:
                continue
            if st == "AT_AddColumn":
                col = cmd.def_
                cname = col.colname
                tname = _type_name(col.typeName)
                cons = list(col.constraints or ())
                default = next((c for c in cons if c.contype.name == "CONSTR_DEFAULT"), None)
                not_null = col.is_not_null or any(c.contype.name == "CONSTR_NOTNULL" for c in cons)
                generated = any(c.contype.name == "CONSTR_GENERATED" for c in cons)
                identity = any(c.contype.name == "CONSTR_IDENTITY" for c in cons)
                volatile = []
                if default is not None:
                    volatile = [f for f in _func_names(default.raw_expr) if f in VOLATILE_DEFAULTS]
                if tname in SERIAL_TYPES or volatile or generated or identity:
                    why = (
                        f"{tname} uses nextval()" if tname in SERIAL_TYPES
                        else "a stored generated column is computed for every row" if generated
                        else "an identity column fills every row from a sequence" if identity
                        else f"default calls volatile {', '.join(sorted(set(volatile)))}()"
                    )
                    add(
                        "LD002",
                        f"Adding {cname} to {target}: {why}, so PostgreSQL rewrites every row while holding ACCESS EXCLUSIVE (reads and writes wait).",
                        table=target,
                        lock="ACCESS EXCLUSIVE",
                        safer="Add the column without the default (or with a constant default), then set the default and backfill existing rows in batches.",
                        docs=DOCS["alter"],
                        tags=["locking", "rewrite"],
                    )
                elif not_null and default is None:
                    add(
                        "LD013",
                        f"{cname} is NOT NULL with no default, so the statement fails if {target} has any rows.",
                        table=target,
                        lock="ACCESS EXCLUSIVE",
                        safer="Add the column nullable (or with a constant default), backfill, then add NOT NULL via a validated CHECK constraint.",
                        docs=DOCS["alter"],
                        tags=["failure"],
                    )
            elif st == "AT_AlterColumnType":
                add(
                    "LD003",
                    f"Changing the type of {target}.{cmd.name} holds ACCESS EXCLUSIVE and rewrites the table and its indexes unless the old type is binary-coercible to the new one. The rehearsal checks whether a rewrite happened.",
                    table=target,
                    lock="ACCESS EXCLUSIVE",
                    safer="Add a new column of the new type, backfill in batches, switch the application, then drop the old column in a later release.",
                    docs=DOCS["alter"],
                    tags=["locking", "rewrite", "compatibility"],
                )
            elif st == "AT_SetNotNull":
                add(
                    "LD004",
                    f"SET NOT NULL on {target}.{cmd.name} scans every row while holding ACCESS EXCLUSIVE, unless a valid CHECK ({cmd.name} IS NOT NULL) constraint already proves it.",
                    table=target,
                    lock="ACCESS EXCLUSIVE",
                    safer="ADD CONSTRAINT ... CHECK (col IS NOT NULL) NOT VALID; VALIDATE CONSTRAINT in a separate step; then SET NOT NULL (fast) and drop the CHECK.",
                    docs=DOCS["alter"],
                    tags=["locking", "scan"],
                )
            elif st == "AT_AddConstraint":
                con = cmd.def_
                ct = con.contype.name
                if ct == "CONSTR_FOREIGN" and not con.skip_validation:
                    other = _relname(con.pktable)
                    add(
                        "LD005",
                        f"The foreign key is validated immediately: {target} and {other} are locked (SHARE ROW EXCLUSIVE) while every row is checked, which blocks writes to both.",
                        table=target,
                        lock="SHARE ROW EXCLUSIVE",
                        safer="ADD CONSTRAINT ... NOT VALID, then VALIDATE CONSTRAINT in a later step (SHARE UPDATE EXCLUSIVE, writes continue).",
                        docs=DOCS["alter"],
                        tags=["locking", "scan"],
                    )
                elif ct == "CONSTR_CHECK" and not con.skip_validation:
                    add(
                        "LD006",
                        f"The CHECK constraint is validated immediately while {target} is under ACCESS EXCLUSIVE.",
                        table=target,
                        lock="ACCESS EXCLUSIVE",
                        safer="ADD CONSTRAINT ... NOT VALID, then VALIDATE CONSTRAINT separately.",
                        docs=DOCS["alter"],
                        tags=["locking", "scan"],
                    )
                elif ct in ("CONSTR_UNIQUE", "CONSTR_PRIMARY") and not con.indexname:
                    add(
                        "LD007",
                        f"The constraint builds a new unique index on {target} while holding ACCESS EXCLUSIVE.",
                        table=target,
                        lock="ACCESS EXCLUSIVE",
                        safer="CREATE UNIQUE INDEX CONCURRENTLY first, then ADD CONSTRAINT ... USING INDEX.",
                        docs=DOCS["alter"],
                        tags=["locking"],
                    )
            elif st == "AT_DropColumn":
                add(
                    "LD009",
                    f"Dropping {target}.{cmd.name} removes its data. Code from the previous release that still reads or writes the column fails as soon as this runs, and a down migration can recreate the column but not its values.",
                    table=target,
                    lock="ACCESS EXCLUSIVE",
                    safer="Stop using the column in a release first, then drop it in a later migration (expand/contract). Keep a backup if the data matters.",
                    docs=DOCS["alter"],
                    tags=["compatibility", "data-loss"],
                )
        if strongest_lock and not existing:
            strongest_lock = None

    elif isinstance(n, ast.RenameStmt):
        rt = n.renameType.name
        target = _relname(n.relation)
        if target not in ctx.created and rt in ("OBJECT_COLUMN", "OBJECT_TABLE", "OBJECT_VIEW"):
            strongest_lock = "ACCESS EXCLUSIVE"
            what = f"column {target}.{n.subname}" if rt == "OBJECT_COLUMN" else f"{target}"
            add(
                "LD008",
                f"Renaming {what} to {n.newname} is instant, but every query from the previous application version that uses the old name fails until the new version is deployed.",
                table=target,
                lock="ACCESS EXCLUSIVE",
                safer="Add the new name alongside the old one (new column kept in sync, or a view), move the application, then remove the old name in a later release.",
                docs=DOCS["alter"],
                tags=["compatibility"],
            )

    elif isinstance(n, ast.DropStmt):
        if n.removeType.name == "OBJECT_TABLE":
            for obj in n.objects or ():
                name = ".".join(_strval(x) for x in obj)
                if name in ctx.created:
                    continue
                strongest_lock = "ACCESS EXCLUSIVE"
                target = name
                add(
                    "LD009",
                    f"Dropping table {name} removes its data permanently; the previous application version fails if it still uses it, and no down migration can bring the rows back.",
                    table=name,
                    lock="ACCESS EXCLUSIVE",
                    safer="Rename it aside or stop using it for one release before dropping; take a backup first.",
                    docs=DOCS["alter"],
                    tags=["compatibility", "data-loss"],
                )

    elif isinstance(n, ast.VacuumStmt):
        opts = {getattr(o, "defname", "") for o in (n.options or ())}
        if "full" in opts or not n.is_vacuumcmd:
            rels = [_relname(r.relation) for r in (n.rels or ())]
            strongest_lock = "ACCESS EXCLUSIVE"
            add(
                "LD012",
                f"{'VACUUM FULL' if n.is_vacuumcmd else 'CLUSTER'} rewrites {', '.join(r for r in rels if r) or 'the tables'} holding ACCESS EXCLUSIVE for the whole rewrite.",
                lock="ACCESS EXCLUSIVE",
                safer="Avoid in migrations. Use pg_repack or plain VACUUM outside the deploy.",
                docs=DOCS["vacuum"],
                tags=["locking", "rewrite"],
            )
    elif isinstance(n, ast.ClusterStmt):
        strongest_lock = "ACCESS EXCLUSIVE"
        add(
            "LD012",
            "CLUSTER rewrites the table holding ACCESS EXCLUSIVE for the whole rewrite.",
            lock="ACCESS EXCLUSIVE",
            safer="Avoid in migrations.",
            docs=DOCS["vacuum"],
            tags=["locking", "rewrite"],
        )

    elif isinstance(n, (ast.UpdateStmt, ast.DeleteStmt)):
        target = _relname(n.relation)
        if n.whereClause is None and target not in ctx.created:
            verb = "UPDATE" if isinstance(n, ast.UpdateStmt) else "DELETE"
            add(
                "LD014",
                f"{verb} without WHERE touches every row of {target} in one transaction: each row stays locked until commit, so concurrent writers to those rows wait, and the change writes WAL for the whole table at once.",
                table=target,
                lock="ROW EXCLUSIVE + row locks",
                safer="Backfill in batches of a few thousand rows (WHERE id BETWEEN ...), each in its own transaction, outside the schema migration.",
                docs=DOCS["update"],
                tags=["locking", "backfill"],
            )

    elif isinstance(n, ast.RefreshMatViewStmt) and not n.concurrent:
        target = _relname(n.relation)
        strongest_lock = "ACCESS EXCLUSIVE"
        add(
            "LD015",
            f"REFRESH MATERIALIZED VIEW {target} holds ACCESS EXCLUSIVE, so reads of the view wait until it finishes.",
            table=target,
            lock="ACCESS EXCLUSIVE",
            safer="REFRESH MATERIALIZED VIEW CONCURRENTLY (needs a unique index on the view).",
            docs=DOCS["matview"],
            tags=["locking"],
        )

    elif isinstance(n, ast.TruncateStmt):
        rels = [_relname(r) for r in (n.relations or ())]
        if any(r not in ctx.created for r in rels):
            strongest_lock = "ACCESS EXCLUSIVE"
            target = ", ".join(r for r in rels if r)
            add(
                "LD009",
                f"TRUNCATE {target} removes all rows; no down migration can restore them.",
                table=target,
                lock="ACCESS EXCLUSIVE",
                safer="Take a backup first and confirm the data is disposable.",
                tags=["data-loss"],
            )

    if strongest_lock in ("ACCESS EXCLUSIVE", "SHARE ROW EXCLUSIVE") and not ctx.lock_timeout_set:
        add(
            "LD010",
            f"This statement waits for {strongest_lock} on {target}. While it waits behind any open transaction, every new query on the table queues behind it, so a short statement can still stall all traffic.",
            table=target,
            lock=strongest_lock,
            safer="SET lock_timeout = '2s' (or similar) at the start of the migration and retry the deploy if it times out.",
            docs=DOCS["lock_timeout"],
            tags=["locking", "lock-queue"],
        )
    return out


def lint_plans(plans: list[Plan], preset_lock_timeout: bool = False, created: set[str] | None = None) -> list[Finding]:
    """Run every rule over the plans in order. Tables created by earlier plans count as new."""
    created = set(created or ())
    findings: list[Finding] = []
    for plan in plans:
        label = f"{plan.migration.label}.{plan.direction}"
        ctx = _Ctx(created, preset_lock_timeout)
        for w in plan.warnings:
            sev, title = RULES[w["rule"]]
            stmt = next((s for s in plan.statements if s.index == w["statement"]), None)
            findings.append(
                Finding(
                    rule=w["rule"],
                    severity=sev,
                    title=w.get("title", title),
                    detail=w["detail"],
                    migration=label,
                    statement=w["statement"],
                    sql=stmt.sql if stmt else "",
                    tags=["framework"],
                )
            )
        for stmt in plan.statements:
            findings.extend(check_statement(stmt, ctx, label))
    findings.sort(key=lambda f: (f.migration, f.statement or 0, SEVERITY_ORDER[f.severity], f.rule))
    return findings
