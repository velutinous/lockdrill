# Static rules

Rules read the PostgreSQL parse tree (libpg_query via pglast) and report **risk indicators**: what PostgreSQL documents a statement will do. A rehearsal then labels each one *confirmed*, *not observed* (listed as inconclusive) or *see app checks*.

Tables created earlier in the same set of pending migrations count as new and empty, so these rules skip them. `SET lock_timeout` in a file, or `limits.lock_timeout` in the lab file, satisfies LD010.

| Rule | Severity | Finding |
|---|---|---|
| LD001 | high | CREATE INDEX without CONCURRENTLY blocks writes |
| LD002 | high | ADD COLUMN with a volatile default rewrites the table |
| LD003 | high | ALTER COLUMN TYPE can rewrite the table under ACCESS EXCLUSIVE |
| LD004 | medium | SET NOT NULL scans the table under ACCESS EXCLUSIVE |
| LD005 | medium | Foreign key validated while locking both tables |
| LD006 | medium | CHECK constraint validated under ACCESS EXCLUSIVE |
| LD007 | high | UNIQUE/PRIMARY KEY constraint builds its index under ACCESS EXCLUSIVE |
| LD008 | high | Rename breaks the previous application version |
| LD009 | high | Drop removes data and breaks the previous application version |
| LD010 | medium | Strong lock requested without lock_timeout |
| LD011 | high | Statement cannot run in this migration's transaction |
| LD012 | high | VACUUM FULL / CLUSTER rewrites the table under ACCESS EXCLUSIVE |
| LD013 | high | ADD COLUMN NOT NULL without a default fails on a non-empty table |
| LD014 | medium | Unbatched UPDATE/DELETE of a whole table |
| LD015 | medium | REFRESH MATERIALIZED VIEW without CONCURRENTLY blocks reads |
| LD101 | medium | x-multi-statement splits this statement |

Every finding in a report carries the lock mode, an explanation, a safer alternative and a link to the PostgreSQL documentation. `lockdrill lint --dir migrations` runs the rules without a database (exit 1 with `--strict` or `--fail-on-high`).

## Not covered yet

- Whether an `ALTER COLUMN TYPE` change is binary-coercible. The rule always fires, and the rehearsal shows whether a rewrite actually happened (`relfilenode` changed).
- Locks taken by functions or procedures called from a migration.
- Exclusion constraints, partition attach/detach, and `ALTER TYPE ... ADD VALUE`.
