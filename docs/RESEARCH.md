# Research notes

Checked on 7 December 2026. These notes say why Lockdrill exists, what it
builds on, and where it is different. Each claim points to its source.

## The problem developers keep hitting

- **The lock queue.** A statement that needs `ACCESS EXCLUSIVE` waits behind
  any running transaction on the table, and while it waits every later query
  on that table queues behind it. So a statement that takes milliseconds can
  still stall all traffic. The fix the articles recommend is `lock_timeout`
  plus retries.
  ([Xata: Schema changes and the Postgres lock queue](https://xata.io/blog/migrations-and-exclusive-locks),
  [postgres.ai: lock_timeout and retries](https://postgres.ai/blog/20210923-zero-downtime-postgres-schema-migrations-lock-timeout-and-retries),
  [GoCardless: zero-downtime Postgres migrations](https://gocardless.com/blog/zero-downtime-postgres-migrations-a-little-help))
- **Operations that are safe in one form and blocking in another**:
  `CREATE INDEX` versus `CREATE INDEX CONCURRENTLY`, a foreign key added
  versus added `NOT VALID` and validated later, a constant default versus a
  volatile one. These come from the PostgreSQL reference pages for
  [ALTER TABLE](https://www.postgresql.org/docs/current/sql-altertable.html),
  [CREATE INDEX](https://www.postgresql.org/docs/current/sql-createindex.html)
  and [explicit locking](https://www.postgresql.org/docs/current/explicit-locking.html).
- **Expand/contract.** Renames and drops break the version of the app that is
  still running during a deploy. Tools such as pgroll exist mainly to let old
  and new schema versions run side by side
  ([xataio/pgroll](https://github.com/xataio/pgroll)).

## Existing tools and the gap

| Tool | What it does | What it does not do |
|---|---|---|
| [squawk](https://github.com/sbdchd/squawk), [eugene lint](https://kaaveland.github.io/eugene/) | Lint migration SQL with the PostgreSQL parser | No database, so nothing is observed |
| [eugene trace](https://kaaveland.github.io/eugene/) | Runs the scripts in a transaction on a temporary server and reports the locks taken, rewrites and new constraints | No concurrent workload, no app compatibility, no recovery testing |
| [pgfence trace](https://github.com/flvmnt/pgfence) | Runs each statement on a Docker Postgres, diffs `pg_locks` and catalogs before and after, and checks them against its static predictions | No concurrent workload, no app compatibility, no recovery testing |
| [pgroll](https://github.com/xataio/pgroll), [Reshape](https://github.com/fabianlindfors/reshape) | Run migrations in an expand/contract way | Tools for running the migration, not for rehearsing it |

What none of them do, and Lockdrill does: run the migration **while
representative reads and writes are going on**, record **who actually
waited and for how long**, run the **previous and next application
versions' checks** against the result, and **rehearse the recovery paths**
(transaction rollback, down migration, restore), each kept separate and
reported as passed, partial or unsupported.

## Name

The brief named the project "MigrationLab". GitHub already has repositories
with that exact name and nearly the same idea (`Maheshsiddu29/MigrationLab`,
`harsha711/MigrationLab`), plus an account called `migrationlab`.
`pg-rehearse` was also taken twice. "Lockdrill" had no repository, PyPI
package or npm package with that name when checked on 2026-12-07.

## Versions this release targets

- **PostgreSQL**: 15, 16, 17, 18 and 19 are supported upstream. 14 reached end
  of life on 12 November 2026
  ([versioning policy](https://www.postgresql.org/support/versioning/)).
  CI runs 15, 17 and 19.
- **Python**: 3.11 to 3.13 (3.10 reached end of life in October 2026).
- **psycopg 3** for connections, COPY and cancellation; **pglast 8**
  (libpg_query, the real PostgreSQL parser) for splitting and rule matching.
- **golang-migrate** file format and PostgreSQL driver semantics
  ([golang-migrate](https://github.com/golang-migrate/migrate),
  [postgres driver](https://github.com/golang-migrate/migrate/tree/master/database/postgres)).
  The driver sends the whole file in one `Exec` with no BEGIN/COMMIT of its
  own, and PostgreSQL runs a multi-statement simple query as one implicit
  transaction unless the text controls transactions itself
  ([protocol: multiple statements in a simple query](https://www.postgresql.org/docs/current/protocol-flow.html#PROTOCOL-FLOW-MULTI-STATEMENT)).
  With `x-multi-statement=true` the file is split on the `;` byte and each piece
  runs on its own. `SetVersion` truncates and re-inserts
  `schema_migrations(version bigint, dirty boolean)` in its own transaction,
  with `dirty=true` before the file runs and `dirty=false` after it.
  `migrate force V` clears the dirty flag without running any SQL.
