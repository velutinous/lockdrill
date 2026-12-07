"""Adapter for golang-migrate (github.com/golang-migrate/migrate) PostgreSQL migrations.

File naming: ``{version}_{title}.up.sql`` and ``{version}_{title}.down.sql``.

Execution semantics mirrored from the postgres driver:
* Default: the whole file is sent as one simple-protocol query, so PostgreSQL runs
  it as one implicit transaction unless the file contains its own BEGIN/COMMIT.
  A file with several statements that includes CREATE INDEX CONCURRENTLY fails.
* ``x-multi-statement=true``: the file is split on ``;`` (textually, not by a
  parser) and each piece runs as its own implicit transaction.
* Bookkeeping table ``schema_migrations(version bigint primary key, dirty boolean)``;
  the version is written with dirty=true before the file runs and dirty=false after.
"""

from __future__ import annotations

import re
from pathlib import Path

from ..errors import ConfigError
from ..sqlsplit import has_explicit_transaction, non_transactional_reason, split_sql
from . import Migration, Plan, Unit

FILE_RE = re.compile(r"^(\d+)_(.+)\.(up|down)\.sql$")
IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class GolangMigrateAdapter:
    name = "golang-migrate"

    def __init__(self, multi_statement: bool = False, table: str = "schema_migrations"):
        if not IDENT_RE.match(table):
            raise ConfigError(f"migrations.table must be a plain identifier, got {table!r}")
        self.multi_statement = bool(multi_statement)
        self.table = table

    def discover(self, directory: Path) -> list[Migration]:
        directory = Path(directory)
        if not directory.is_dir():
            raise ConfigError(f"migrations directory not found: {directory}")
        found: dict[int, Migration] = {}
        for p in sorted(directory.iterdir()):
            m = FILE_RE.match(p.name)
            if not m:
                continue
            version, title, direction = int(m.group(1)), m.group(2), m.group(3)
            mig = found.get(version)
            if mig is None:
                mig = found[version] = Migration(version=version, name=title, up_path=None)  # type: ignore[arg-type]
            elif mig.name != title:
                raise ConfigError(f"version {version} has two titles: {mig.name!r} and {title!r}")
            if direction == "up":
                if mig.up_path is not None:
                    raise ConfigError(f"duplicate up migration for version {version}")
                mig.up_path = p
            else:
                mig.down_path = p
        for v, mig in found.items():
            if mig.up_path is None:
                raise ConfigError(f"version {v} has a down migration but no up migration")
        return [found[v] for v in sorted(found)]

    def plan(self, migration: Migration, direction: str = "up") -> Plan:
        path = migration.up_path if direction == "up" else migration.down_path
        if path is None:
            raise ConfigError(f"{migration.label} has no {direction} migration")
        text = Path(path).read_text(encoding="utf-8")
        stmts = split_sql(text, str(path))
        warnings: list[dict] = []
        if self.multi_statement:
            for s in stmts:
                if ";" in s.sql:
                    warnings.append(
                        {
                            "rule": "LD101",
                            "statement": s.index,
                            "title": "x-multi-statement splits this statement",
                            "detail": "golang-migrate's multi-statement mode splits on ';' without parsing, so a ';' inside a string, comment or function body breaks this statement apart.",
                        }
                    )
            units = [Unit([s], transactional=False) for s in stmts]
            mode = "x-multi-statement: each statement runs in its own implicit transaction"
        elif has_explicit_transaction(stmts) or len(stmts) <= 1:
            units = [Unit(stmts, transactional=False)]
            mode = (
                "single statement (autocommit)"
                if len(stmts) <= 1
                else "file manages its own BEGIN/COMMIT"
            )
        else:
            units = [Unit(stmts, transactional=True)]
            mode = "whole file in one implicit transaction"
            for s in stmts:
                reason = non_transactional_reason(s)
                if reason:
                    warnings.append(
                        {
                            "rule": "LD011",
                            "statement": s.index,
                            "title": "Statement cannot run in this migration's transaction",
                            "detail": f"{reason}. golang-migrate sends the whole file as one query, so PostgreSQL wraps it in an implicit transaction and this file fails. Put the statement in a migration file of its own.",
                        }
                    )
        return Plan(migration=migration, direction=direction, units=units, mode=mode, warnings=warnings)

    def tracking_sql(self) -> list[str]:
        return [
            f"CREATE TABLE IF NOT EXISTS {self.table} (version bigint NOT NULL PRIMARY KEY, dirty boolean NOT NULL)"
        ]

    def set_version_sql(self, version: int | None, dirty: bool) -> list[tuple[str, tuple]]:
        out: list[tuple[str, tuple]] = [(f"TRUNCATE {self.table}", ())]
        if version is not None:
            out.append((f"INSERT INTO {self.table} (version, dirty) VALUES (%s, %s)", (version, dirty)))
        return out

    def read_version_sql(self) -> str:
        return f"SELECT version, dirty FROM {self.table} LIMIT 1"
