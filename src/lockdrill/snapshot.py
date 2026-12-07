"""Schema snapshots, fingerprints and data checksums.

A snapshot is a normalised description of every user object (columns, indexes
with validity, constraints with validation state, views, triggers, sequences
and functions) read from the catalogs, so two databases can be compared
exactly and the difference explained.
"""

from __future__ import annotations

import hashlib
import json

import psycopg
from psycopg import sql

EXCLUDE_NS = ("pg_catalog", "information_schema", "pg_toast")

COLUMNS_SQL = """
SELECT n.nspname, c.relname, c.relkind, a.attname, format_type(a.atttypid, a.atttypmod),
       a.attnotnull, pg_get_expr(d.adbin, d.adrelid), a.attgenerated, a.attidentity
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
JOIN pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE a.attnum > 0 AND NOT a.attisdropped AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast') AND n.nspname NOT LIKE 'pg_temp%%'
ORDER BY 1, 2, a.attnum
"""

INDEXES_SQL = """
SELECT n.nspname, t.relname, i.relname, pg_get_indexdef(x.indexrelid), x.indisvalid, x.indisready
FROM pg_index x
JOIN pg_class i ON i.oid = x.indexrelid
JOIN pg_class t ON t.oid = x.indrelid
JOIN pg_namespace n ON n.oid = i.relnamespace
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
ORDER BY 1, 2, 3
"""

CONSTRAINTS_SQL = """
SELECT n.nspname, coalesce(t.relname, ''), con.conname, con.contype, pg_get_constraintdef(con.oid), con.convalidated
FROM pg_constraint con
JOIN pg_namespace n ON n.oid = con.connamespace
LEFT JOIN pg_class t ON t.oid = con.conrelid
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
ORDER BY 1, 2, 3
"""

VIEWS_SQL = """
SELECT n.nspname, c.relname, c.relkind, pg_get_viewdef(c.oid, true)
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('v', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema')
ORDER BY 1, 2
"""

TRIGGERS_SQL = """
SELECT n.nspname, c.relname, tg.tgname, pg_get_triggerdef(tg.oid)
FROM pg_trigger tg JOIN pg_class c ON c.oid = tg.tgrelid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE NOT tg.tgisinternal AND n.nspname NOT IN ('pg_catalog', 'information_schema')
ORDER BY 1, 2, 3
"""

FUNCTIONS_SQL = """
SELECT n.nspname, p.proname, pg_get_function_identity_arguments(p.oid), md5(p.prosrc)
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
  AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
ORDER BY 1, 2, 3
"""

SEQUENCES_SQL = """
SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind = 'S' AND n.nspname NOT IN ('pg_catalog', 'information_schema') ORDER BY 1, 2
"""

TYPES_SQL = """
SELECT n.nspname, t.typname, t.typtype,
       coalesce((SELECT string_agg(e.enumlabel, ',' ORDER BY e.enumsortorder) FROM pg_enum e WHERE e.enumtypid = t.oid), '')
FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace
WHERE t.typtype IN ('e', 'd') AND n.nspname NOT IN ('pg_catalog', 'information_schema')
ORDER BY 1, 2
"""

RELFILENODES_SQL = """
SELECT n.nspname || '.' || c.relname, c.relkind, c.relfilenode
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'i', 'm', 't') AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
"""


def snapshot(conn: psycopg.Connection, ignore_tables: tuple[str, ...] = ()) -> dict:
    """Return {object_key: description} for every user object."""
    out: dict[str, str] = {}
    ign = set(ignore_tables)

    def skip(table: str) -> bool:
        return table in ign

    for ns, rel, kind, col, typ, notnull, default, gen, ident in conn.execute(COLUMNS_SQL):
        if skip(rel):
            continue
        desc = typ + (" NOT NULL" if notnull else "") + (f" DEFAULT {default}" if default and not gen else "")
        if gen:
            desc += f" GENERATED {default}"
        if ident:
            desc += f" IDENTITY {ident}"
        out[f"column {ns}.{rel}.{col}"] = desc
        out.setdefault(f"relation {ns}.{rel}", {"r": "table", "p": "partitioned table", "v": "view", "m": "materialized view", "f": "foreign table"}[kind])
    for ns, table, name, idef, valid, ready in conn.execute(INDEXES_SQL):
        if skip(table):
            continue
        out[f"index {ns}.{name}"] = idef + ("" if valid else " [INVALID]") + ("" if ready else " [NOT READY]")
    for ns, table, name, _ctype, cdef, validated in conn.execute(CONSTRAINTS_SQL):
        if skip(table):
            continue
        out[f"constraint {ns}.{table}.{name}"] = cdef + ("" if validated else " [NOT VALIDATED]")
    for ns, name, _kind, vdef in conn.execute(VIEWS_SQL):
        out[f"viewdef {ns}.{name}"] = " ".join((vdef or "").split())
    for ns, table, name, tdef in conn.execute(TRIGGERS_SQL):
        out[f"trigger {ns}.{table}.{name}"] = tdef
    for ns, name, args, src in conn.execute(FUNCTIONS_SQL):
        out[f"function {ns}.{name}({args})"] = src
    for ns, name in conn.execute(SEQUENCES_SQL):
        out[f"sequence {ns}.{name}"] = "sequence"
    for ns, name, kind, labels in conn.execute(TYPES_SQL):
        out[f"type {ns}.{name}"] = ("enum " + labels) if kind == "e" else "domain"
    return out


def fingerprint(snap: dict) -> str:
    return hashlib.sha256(json.dumps(snap, sort_keys=True).encode()).hexdigest()[:16]


def diff(before: dict, after: dict) -> dict:
    added = sorted(k for k in after if k not in before)
    removed = sorted(k for k in before if k not in after)
    changed = sorted(k for k in after if k in before and before[k] != after[k])
    return {
        "added": [{"object": k, "now": after[k]} for k in added],
        "removed": [{"object": k, "was": before[k]} for k in removed],
        "changed": [{"object": k, "was": before[k], "now": after[k]} for k in changed],
        "equal": not (added or removed or changed),
    }


def relfilenodes(conn: psycopg.Connection) -> dict[str, tuple[str, int]]:
    return {name: (kind, node) for name, kind, node in conn.execute(RELFILENODES_SQL)}


def user_tables(conn: psycopg.Connection, ignore: tuple[str, ...] = ()) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind IN ('r','p') AND n.nspname NOT IN ('pg_catalog','information_schema','pg_toast') "
        "AND n.nspname NOT LIKE 'pg_temp%%' ORDER BY 1, 2"
    ).fetchall()
    return [(ns, t) for ns, t in rows if t not in ignore]


def data_checksums(conn: psycopg.Connection, ignore: tuple[str, ...] = ()) -> dict[str, dict]:
    """Order-independent checksum of every row of every user table."""
    out = {}
    for ns, t in user_tables(conn, ignore):
        q = sql.SQL(
            "SELECT count(*), coalesce(md5(string_agg(h, '' ORDER BY h)), '') FROM (SELECT md5(x::text) AS h FROM {}.{} x) s"
        ).format(sql.Identifier(ns), sql.Identifier(t))
        n, h = conn.execute(q).fetchone()
        out[f"{ns}.{t}"] = {"rows": n, "checksum": h[:16]}
    return out


def compare_data(before: dict, after: dict) -> list[dict]:
    diffs = []
    for k in sorted(set(before) | set(after)):
        b, a = before.get(k), after.get(k)
        if b != a:
            diffs.append({"table": k, "before": b, "after": a})
    return diffs
