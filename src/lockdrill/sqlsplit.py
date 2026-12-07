"""Split migration SQL into statements using the PostgreSQL parser (libpg_query via pglast)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from pglast import parse_sql
from pglast.parser import ParseError

from .errors import ConfigError


@dataclass
class Statement:
    index: int
    sql: str
    node: Any = field(repr=False, default=None)
    kind: str = ""

    @property
    def is_transaction_control(self) -> bool:
        return self.kind == "TransactionStmt"


def split_sql(text: str, source: str = "<sql>") -> list[Statement]:
    """Return the statements in ``text`` with their AST nodes.

    Uses byte offsets reported by the parser so comments and string literals
    containing semicolons are handled exactly as PostgreSQL handles them.
    """
    try:
        raw = parse_sql(text)
    except ParseError as exc:  # pragma: no cover - message formatting only
        raise ConfigError(f"{source}: SQL parse error: {exc}") from exc
    data = text.encode("utf-8")
    out: list[Statement] = []
    for i, rs in enumerate(raw):
        start = rs.stmt_location or 0
        length = rs.stmt_len or (len(data) - start)
        sql = data[start : start + length].decode("utf-8").strip()
        out.append(Statement(index=i, sql=sql, node=rs.stmt, kind=type(rs.stmt).__name__))
    return out


def non_transactional_reason(stmt: Statement) -> str | None:
    """Why a statement cannot run inside a transaction block, or None."""
    n = stmt.node
    k = stmt.kind
    if k == "IndexStmt" and getattr(n, "concurrent", False):
        return "CREATE INDEX CONCURRENTLY cannot run inside a transaction block"
    if k == "DropStmt" and getattr(n, "concurrent", False):
        return "DROP INDEX CONCURRENTLY cannot run inside a transaction block"
    if k == "ReindexStmt":
        params = getattr(n, "params", None) or ()
        for p in params:
            if getattr(p, "defname", "") == "concurrently":
                return "REINDEX CONCURRENTLY cannot run inside a transaction block"
    if k == "VacuumStmt" and getattr(n, "is_vacuumcmd", True):
        return "VACUUM cannot run inside a transaction block"
    if k in ("CreatedbStmt", "DropdbStmt", "CreateTableSpaceStmt", "DropTableSpaceStmt", "AlterSystemStmt"):
        return f"{k} cannot run inside a transaction block"
    if k == "CreateSubscriptionStmt":
        return "CREATE SUBSCRIPTION cannot run inside a transaction block"
    return None


def has_explicit_transaction(stmts: list[Statement]) -> bool:
    return any(s.is_transaction_control for s in stmts)
