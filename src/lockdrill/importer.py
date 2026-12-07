"""Import schema metadata from a file you exported yourself, with redaction.

Lockdrill never connects to your production database. If you want the
rehearsal schema to match production, export it yourself
(``pg_dump --schema-only``) and run ``lockdrill import-schema`` on the file.
The importer keeps only structural DDL and removes anything that can carry
data or secrets:

* table data (COPY blocks and INSERT statements) - counted and dropped;
* ownership, grants, row security policies with role names, security labels;
* comments (often contain notes, ticket links or personal names);
* roles, user mappings, servers, subscriptions and publications (connection strings, passwords);
* psql meta-commands (``\\connect``, ``\\restrict`` ...) and SET lines.

Identifiers can also be renamed through a mapping file so the rehearsal
project contains no internal names, and every remaining string literal can be
replaced by a placeholder.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from pglast import parse_sql
from pglast.parser import ParseError

from .errors import ConfigError

DROP_KINDS = {
    "GrantStmt": "grants",
    "GrantRoleStmt": "grants",
    "AlterOwnerStmt": "ownership",
    "CommentStmt": "comments",
    "SecLabelStmt": "security labels",
    "CreateRoleStmt": "roles",
    "AlterRoleStmt": "roles",
    "AlterRoleSetStmt": "roles",
    "CreateUserMappingStmt": "user mappings",
    "AlterUserMappingStmt": "user mappings",
    "CreateForeignServerStmt": "foreign servers",
    "AlterForeignServerStmt": "foreign servers",
    "CreateSubscriptionStmt": "subscriptions",
    "AlterSubscriptionStmt": "subscriptions",
    "CreatePublicationStmt": "publications",
    "AlterPublicationStmt": "publications",
    "InsertStmt": "data rows (INSERT)",
    "CopyStmt": "data (COPY)",
    "VariableSetStmt": "SET commands",
    "SelectStmt": "SELECT calls (e.g. pg_catalog.set_config)",
    "AlterDefaultPrivilegesStmt": "grants",
    "CreatePolicyStmt": "row security policies",
    "AlterPolicyStmt": "row security policies",
    "AlterDatabaseSetStmt": "database settings",
    "AlterDatabaseStmt": "database settings",
    "CreatedbStmt": "CREATE DATABASE",
}


@dataclass
class ImportResult:
    sql: str
    kept: int = 0
    removed: dict[str, int] = field(default_factory=dict)
    copy_rows_dropped: int = 0
    renamed: int = 0


def _strip_copy_blocks(text: str) -> tuple[str, int]:
    """Remove ``COPY ... FROM stdin;`` statements and their data up to the ``\\.`` line."""
    out, rows, in_copy = [], 0, False
    for line in text.splitlines(keepends=True):
        if in_copy:
            if line.rstrip("\r\n") == "\\.":
                in_copy = False
            else:
                rows += 1
            continue
        if re.match(r"^\s*COPY\s.+\sFROM\s+stdin", line, re.I):
            in_copy = True
            continue
        out.append(line)
    return "".join(out), rows


def import_schema(text: str, rename: dict[str, str] | None = None, mask_literals: bool = False) -> ImportResult:
    text, copy_rows = _strip_copy_blocks(text)
    # psql meta-commands are not SQL; drop them before parsing.
    meta = sum(1 for ln in text.splitlines() if ln.lstrip().startswith("\\"))
    text = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("\\"))
    try:
        raw = parse_sql(text)
    except ParseError as exc:
        raise ConfigError(f"could not parse the schema file: {exc}") from exc
    data = text.encode("utf-8")
    kept: list[str] = []
    removed: dict[str, int] = {}
    if copy_rows:
        removed["data (COPY)"] = 1
    if meta:
        removed["psql meta-commands"] = meta
    for rs in raw:
        kind = type(rs.stmt).__name__
        start = rs.stmt_location or 0
        length = rs.stmt_len or (len(data) - start)
        stmt = data[start : start + length].decode("utf-8").strip()
        reason = DROP_KINDS.get(kind)
        if kind == "AlterTableStmt" and re.search(r"\bOWNER\s+TO\b", stmt, re.I):
            reason = "ownership"
        if reason:
            removed[reason] = removed.get(reason, 0) + 1
            continue
        kept.append(stmt)
    out = ";\n\n".join(kept) + (";\n" if kept else "")
    renamed = 0
    if rename:
        for old, new in sorted(rename.items(), key=lambda kv: -len(kv[0])):
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_$]*$", old) or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", new):
                raise ConfigError(f"rename map entries must be plain identifiers: {old!r} -> {new!r}")
            out, n = re.subn(rf'(?<![A-Za-z0-9_$"])"?{re.escape(old)}"?(?![A-Za-z0-9_$])', new, out)
            renamed += n
    if mask_literals:
        out = re.sub(r"(?<![A-Za-z0-9_])'(?:[^']|'')*'", "'redacted'", out)
    # Validate that the result still parses.
    try:
        parse_sql(out)
    except ParseError as exc:
        raise ConfigError(f"the redacted schema no longer parses ({exc}); check the rename map") from exc
    header = "-- Imported by lockdrill import-schema. Structural DDL only; data, grants, owners, comments and connection settings removed.\n\n"
    return ImportResult(sql=header + out, kept=len(kept), removed=removed, copy_rows_dropped=copy_rows, renamed=renamed)
