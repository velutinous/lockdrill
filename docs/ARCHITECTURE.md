# Architecture

Lockdrill is a single Python package with no service component. One command,
`lockdrill rehearse`, runs a pipeline in one process. The process uses a few
threads, each with its own PostgreSQL connection.

```
lab file (YAML) ──► config ──► adapter (golang-migrate) ──► plans ──► rules (static)
                                                              │
        ┌─────────────────────────────────────────────────────┘
        ▼
 provision ──► base DB: schema + baseline migrations + synthetic data ──► snapshot + checksums
        │                         │ CREATE DATABASE … TEMPLATE
        │                         ▼
        │       run DB: checks before ─► workload threads ─┐
        │                                lock observer ────┤ (sampling pg_locks / pg_stat_activity)
        │                                executor ─────────┘ (statement by statement)
        │                         ▼
        │              checks after ─► failure recovery (if a migration failed)
        │
        ├──► recovery DBs (each a fresh TEMPLATE copy): transaction · down · restore
        ▼
 teardown (always) ──► report: JSON + self-contained HTML timeline + Markdown + workload.jsonl
```

## Modules

| Module | Responsibility |
|---|---|
| `config.py` | Loads and validates the lab file, including `extends:`. Rejects unknown keys and unsafe values (server settings, image names, shell-string commands) before anything runs. |
| `adapters/` | Framework adapters. `golang_migrate.py` discovers `NNN_name.up/down.sql`, decides the transaction boundaries the framework would use, and writes `schema_migrations` the same way (dirty before, clean after). The `MigrationAdapter` protocol is in `adapters/__init__.py`. |
| `sqlsplit.py` | Splits SQL with libpg_query (pglast). Statement boundaries are therefore exactly PostgreSQL's, including dollar quotes and comments. Also identifies statements that cannot run in a transaction. |
| `rules.py` | Static risk rules on the parse tree (LD001–LD015, LD101). Each rule names the lock mode, explains its effect, suggests a safer form and links the PostgreSQL docs. |
| `provision.py` | `DockerServer` (labelled container, 127.0.0.1 only, random port and password, CPU/memory limits) and `ExistingServer` (a server you supply, behind guards). `cleanup_containers()` removes anything labelled `io.lockdrill`. |
| `datagen.py` | Deterministic generators (seeded per table and column), streamed with COPY. Records a SHA-256 fingerprint of the generated values. |
| `workload.py` | N client threads, each with its own connection, `application_name` and `statement_timeout`, sending weighted operations. `dedicated` + `hold` operations simulate long-running transactions. |
| `observer.py` | A sampling thread (default every 50 ms) that turns `pg_stat_activity` + `pg_blocking_pids()` and `pg_locks` into intervals: who waited on whom, and which relation locks the migration held. |
| `executor.py` | Runs plans one statement at a time with the framework's transaction boundaries. Records timing, SQLSTATE, locks held inside the transaction, and table rewrites (`relfilenode` changes). |
| `snapshot.py` | Catalog-based schema snapshot (columns, indexes with validity, constraints with validation state, views, triggers, functions, sequences, types), diff, and order-independent per-table data checksums. |
| `checks.py` | Invariants (SQL with an expected value), app checks (named SQL in a rolled-back transaction, or an argv command with `DATABASE_URL`), and automatic checks (invalid indexes, NOT VALID constraints). |
| `recovery.py` | The three recovery paths, each on its own template copy. |
| `rehearse.py` | The pipeline, phase timing, cancellation wiring, and failure-state recovery. |
| `report/` | Analysis into the four result buckets, the HTML viewer (one file with inline JSON, no network), and Markdown for PR comments. |
| `importer.py` | `import-schema`: strips data, owners, grants, comments, roles, subscriptions and meta-commands from a schema dump you made yourself, and can rename identifiers. |

## Key decisions

1. **Statement by statement, but with the framework's semantics.** Running
   each statement separately is what makes per-statement timing, locks and
   rewrites visible. Wrapping a default golang-migrate file in BEGIN/COMMIT
   gives the same atomicity as its implicit transaction. A file the
   framework cannot run (for example `CREATE INDEX CONCURRENTLY` next to
   other statements) fails the same way here, and rule LD011 explains why.
2. **Template copies instead of regenerating data.** The baseline database
   is built once. The rehearsal database and each recovery path get their
   own `CREATE DATABASE … TEMPLATE` copy, so recovery paths cannot affect
   each other or the main run.
3. **Sampling for observation.** Sampling `pg_locks` is portable across
   versions and needs no extensions or superuser rights. The cost is
   resolution: waits shorter than the interval can be missed. The report
   states the interval and the number of samples.
4. **Evidence over prediction.** Static findings are cross-checked against
   what happened and labelled "confirmed", "not observed" or "see app
   checks". A finding that was not observed is reported as **inconclusive**,
   not as safe.
5. **Four separate result buckets.** Observed problems, static risk
   indicators, successful checks and inconclusive results are never merged
   into one score.
6. **No production access.** Nothing connects to a database the user did not
   make disposable. Schema import works on files only.
7. **Small dependency set.** psycopg, pglast and PyYAML. The HTML viewer is
   dependency-free vanilla JS with a strict CSP.

## Cancellation and bounds

- `limits.total_timeout` arms a timer. On expiry, or on SIGINT/SIGTERM, the
  `CancelToken` callbacks stop the workload and call `pg_cancel_backend()` on
  the migration and workload sessions.
- Every phase sits inside `try/finally`. Teardown removes the container (or
  drops the `lockdrill_<run>_*` databases in DSN mode) unless `--keep` is
  given.
- Per-statement bounds: `limits.statement_timeout` for the migration,
  `workload.statement_timeout` for clients, 10 s for SQL app checks,
  `apps[].timeout` for commands, and 2 s for observer queries.
- Exit codes: 0 no observed problems, 1 problems (or per `--fail-on`),
  2 configuration or safety refusal, 3 infrastructure error, 124 timed out,
  130 cancelled.

## Adding a framework

See [ADAPTERS.md](ADAPTERS.md).
