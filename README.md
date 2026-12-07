# Lockdrill

**Rehearse PostgreSQL migrations before they reach production.** Lockdrill
runs your pending migrations in a disposable database full of synthetic
data while a concurrent workload keeps reading and writing. It records who
waited on which lock and for how long, checks whether the previous and next
versions of your app still work, and rehearses three recovery paths. The
result is a report that keeps four things apart: what went wrong, what the
SQL is documented to risk, what passed, and what this rehearsal could not
establish.

> **Status: beta (0.1.0b1).** It works end to end and is tested against
> PostgreSQL 15, 17 and 19 in CI. Expect the lab file format to change before 1.0.

![Rehearsal report for a plain CREATE INDEX: six writers blocked while the index builds](docs/images/1-blocking-top.png)

*Real output from `examples/orders/1-blocking.yaml`: a plain `CREATE INDEX`
on 600,000 synthetic orders. Reads continue; every write waits for the
whole build, and completed operations drop to zero for that window.*

## Why

Linters such as squawk and eugene tell you that `CREATE INDEX` takes a SHARE
lock. Tracers such as eugene trace and pgfence show which locks a migration
takes on a real server. What they do not show is what that lock does to
**traffic**. Nor do they show whether the app version that is still running
survives the new schema, or whether your recovery plan works. Lockdrill
rehearses all three:

| | Lint (squawk, eugene lint) | Trace (eugene trace, pgfence) | **Lockdrill** |
|---|---|---|---|
| Parses SQL with the PostgreSQL parser | ✓ | ✓ | ✓ |
| Runs migrations on a real, disposable PostgreSQL | | ✓ | ✓ |
| Concurrent reads and writes during the migration | | | ✓ |
| Who waited, on whom, for how long (lock queue included) | | | ✓ |
| Previous and next app versions checked against the result | | | ✓ |
| Rollback, down migration and restore each rehearsed | | | ✓ |
| Data invariants before and after | | | ✓ |

The sources and the gap are documented in [docs/RESEARCH.md](docs/RESEARCH.md).

## Install

Requirements: Python 3.11+ and Docker (or a disposable PostgreSQL server; see
[DSN mode](#use-an-existing-disposable-server)).

```bash
pipx install https://github.com/velutinous/lockdrill/releases/download/v0.1.0b1/lockdrill-0.1.0b1-py3-none-any.whl
# or: pip install lockdrill-0.1.0b1-py3-none-any.whl  (download it from the release page first)
lockdrill doctor        # checks Docker, psycopg/libpq and pglast
```

Lockdrill is not on PyPI yet. Install the wheel from the
[release](https://github.com/velutinous/lockdrill/releases/tag/v0.1.0b1) and
check it against `SHA256SUMS`.

## Quick start

```bash
lockdrill init my-lab             # a starter lab: schema, one migration, workload, checks
lockdrill rehearse my-lab         # ~30 s; writes my-lab/lockdrill-runs/<time>-<run>/report.html
```

To rehearse your own project, point a lab file at your migrations:

```yaml
version: 1
postgres: {image: postgres:17}          # your production major version
schema: schema.sql                      # production's schema today (see "Import a schema")
migrations: {framework: golang-migrate, dir: db/migrations, current: 41}
dataset:
  seed: 1
  tables:
    orders: {rows: 1000000, columns: {status: {gen: choice, values: [new, paid]}}}
workload:
  clients: 8
  operations:
    - {name: read, sql: "SELECT * FROM orders WHERE id = %(id)s", params: {id: {gen: ref, table: orders, column: id}}}
    - {name: pay, kind: write, sql: "UPDATE orders SET status = 'paid' WHERE id = %(id)s", params: {id: {gen: ref, table: orders, column: id}}}
apps:
  - {name: current, role: previous, checks: checks/current.sql}
```

The full reference is [docs/LAB_FILE.md](docs/LAB_FILE.md).

## The demonstration

`examples/orders` contains a small "orders" service with two app versions
([`orders_app`](examples/orders/orders_app): repository, contract checks and
a tiny HTTP server) and five scenarios. Every number below comes from a run
on this repository's development machine (4 vCPU, the PostgreSQL 17
container limited to 2 CPUs and 1 GB). Run them yourself with
`lockdrill rehearse examples/orders/<scenario>.yaml`.

| Scenario | What the rehearsal showed |
|---|---|
| [1 · CREATE INDEX blocks writes](examples/orders/migrations/1-blocking) | The index build took 0.59–1.15 s across six runs. All six clients waited on it, and completed operations fell from about 1,000/s to 10/s while it ran. |
| [2 · Lock queue](examples/orders/migrations/2-lock-queue) | A metadata-only `ADD COLUMN` waited 1.5 s behind a long-running report, and every read and write queued behind it. With `limits.lock_timeout: 300ms` it fails fast with SQLSTATE 55P03 instead. |
| [3 · Rename](examples/orders/migrations/3-rename) | `RENAME COLUMN name TO full_name`: v1 traffic failed at once with SQLSTATE 42703 and v1's contract checks failed. v2 failed before the migration and passed after it, so Lockdrill reports that v2 needs the migration deployed first. |
| [4 · Staged alternative](examples/orders/migrations/4-staged) | Add the column, keep it in sync with a trigger, backfill in committed batches, then index it concurrently. v1 and v2 both pass, the backfill invariant holds, and there are no observed problems. |
| [5 · Failed migration](examples/orders/migrations/5-failure) | `CREATE UNIQUE INDEX CONCURRENTLY` over duplicate data failed with 23505 and left an INVALID index, with version 2 marked dirty. Running the down migration from that state brought the schema back exactly; restore from `pg_dump` also passed. |

![Lock queue: the migration waits behind a report and every client waits behind the migration](docs/images/2-lock-queue-top.png)

![Rename: v1 fails after the migration, v2 needs it first](docs/images/3-rename-apps.png)

![Failure recovery and the three recovery paths](docs/images/5-failure-recovery.png)

A [short screen recording](docs/demo/lockdrill-demo.mp4) shows a real run and
the report it produced. The report pages from these runs are published as
[static examples on GitHub Pages](https://velutinous.github.io/lockdrill/).
They are static HTML files: nothing runs on Pages.

## What a rehearsal does

1. **Provision** a fresh `postgres:<version>` container on 127.0.0.1 with a random port and password, plus CPU and memory limits.
2. **Baseline**: your schema plus the migrations up to `current`, then **deterministic synthetic data** loaded with COPY and fingerprinted.
3. Copy the baseline (`CREATE DATABASE … TEMPLATE`), then run **invariants and app checks** before the migration.
4. Start the **workload** and the **lock observer** (`pg_stat_activity`, `pg_blocking_pids()` and `pg_locks`, sampled every 50 ms).
5. **Run the migration statement by statement** with golang-migrate's transaction boundaries and dirty-flag bookkeeping, recording duration, SQLSTATE, locks held and table rewrites.
6. Run **invariants, app checks and automatic checks** again (invalid indexes, constraints left NOT VALID).
7. If a migration failed, **rehearse recovery from the failed state**.
8. Rehearse **transaction rollback, down migration and restore**, each on its own fresh copy.
9. **Tear everything down**, then write `report.html`, `report.md`, `report.json` and `workload.jsonl`.

Exit status: `0` no observed problems, `1` observed problems (`--fail-on
static|inconclusive|never` changes this), `2` configuration or safety
refusal, `3` infrastructure error, `124` timed out, `130` cancelled.

## Reading the results

- **Observed problems**: something failed or blocked in *this* rehearsal (a
  migration error, workload queries slower than `limits.max_lock_wait`, a
  migration stuck in the lock queue, app checks failing after the migration,
  a broken invariant, an INVALID index, or a failed recovery path).
- **Static risk indicators**: what PostgreSQL documents the statement will
  do ([16 rules](docs/RULES.md)), each marked *confirmed* or *not observed*
  by the rehearsal.
- **Successful checks**: what was tested here and passed.
- **Inconclusive**: what this run could not establish, for example a locking
  rule that did not reproduce at this data size, or a recovery path that is
  unsupported for a file.

**This is not a downtime forecast.** A rehearsal on 650,000 synthetic rows
says nothing reliable about how long a statement takes on 2 billion
production rows. Each report lists the differences that matter: data size,
workload shape, long transactions, server settings, hardware and
replication. It shows *that* a statement blocks writes, *what* the
previous app version does, and *whether* your recovery path works.

## Recovery

| Path | What is tested | Reported as |
|---|---|---|
| Transactional rollback | Each file runs inside BEGIN … ROLLBACK, then schema and every row are compared. | *unsupported* for files with `CONCURRENTLY`, VACUUM, their own BEGIN/COMMIT, or a CALL that may commit |
| Down migration | All ups, then all downs in reverse, then schema and data are compared with the baseline. | *partial* when the schema comes back but the data does not (for example after a dropped column) |
| Restore | `pg_dump -Fc` before, migrations applied, then `pg_restore` into a new database and compared. | timings refer to the synthetic dataset only |
| From the failed state | When a migration fails, its down migration is run against the partial state, and Lockdrill prints the operator steps (`migrate force`). | *unsupported* when no down migration exists |

Lockdrill never assumes a migration is reversible.

## More commands

```bash
lockdrill lint --dir db/migrations --fail-on-high   # static rules only, no database
lockdrill bench examples/orders/1-blocking.yaml --repeat 5   # spread of timings over repeated runs
lockdrill view lockdrill-runs/<run> --markdown summary.md   # re-render a report
lockdrill import-schema prod-schema.sql --out schema.sql --rename names.yaml
lockdrill cleanup                                    # remove containers left by --keep or a crash
```

### Import a schema

Lockdrill never connects to production. Export the schema yourself
(`pg_dump --schema-only`). `import-schema` keeps only structural DDL. It
drops data, owners, grants, comments, roles, user mappings, subscriptions and
psql meta-commands, can rename identifiers and mask literals, and checks that
the result still parses.

### Use an existing disposable server

```bash
export LOCKDRILL_DSN=postgresql://postgres:pw@localhost:5433/postgres
lockdrill rehearse my-lab --dsn-env LOCKDRILL_DSN
```

Lockdrill refuses a standby, or a server that holds any database besides the
defaults and its own `lockdrill_*` ones (unless `--allow-other-databases` is
given). It only creates and drops `lockdrill_<run>_*` databases.

### Container

```bash
docker compose up -d postgres
docker compose run --rm lockdrill rehearse examples/orders/1-blocking.yaml --dsn-env LOCKDRILL_DSN --out /work/runs/demo
docker compose down -v
```

Alternatively, mount the Docker socket to let the image start its own containers.

### In CI

Run `lockdrill rehearse` in a job that has Docker (GitHub's `ubuntu-latest`
does), upload `report.html` as an artifact, and post `report.md` as the
pull request comment or step summary. [This repository's CI](.github/workflows/ci.yml)
does this for the five demo scenarios.

## Benchmarks

`lockdrill bench` repeats a rehearsal with the same seed and reports the
median, minimum and maximum. The method and the measured results, with
their environment, are in [docs/BENCHMARKS.md](docs/BENCHMARKS.md).

## Limitations

- **One framework**: golang-migrate (SQL files). Flyway, dbmate, Alembic and
  Rails need adapters ([docs/ADAPTERS.md](docs/ADAPTERS.md)).
- **PostgreSQL only**, majors 15–19. Extensions such as PostGIS work only if
  the image you choose has them.
- **Sampled lock observation**: waits shorter than the sampling interval
  (50 ms by default) can be missed.
- **Synthetic data has no production skew**: it has no hot rows, no
  realistic bloat and no TOAST-heavy values unless you model them. Size and
  timing do not transfer to production.
- **No replication**: WAL volume, replica lag and standby conflicts are not measured.
- **App command checks run your code** on your machine. Use `--no-commands`
  for untrusted labs. See [docs/SECURITY_MODEL.md](docs/SECURITY_MODEL.md).
- **Docker mode** needs access to the Docker daemon.
- Tested on Linux. macOS should work with Docker Desktop but has not been
  tested. Windows (outside WSL) is not supported.

## Roadmap

Kept short on purpose:

1. Flyway and dbmate adapters.
2. `lockdrill comment`: post `report.md` to a pull request from CI.
3. Per-statement `EXPLAIN` of workload queries before and after (plan regressions).
4. Optional event-based lock capture (`log_lock_waits` parsing) to complement sampling.
5. Publish to PyPI after the beta.

## Documentation

[Architecture](docs/ARCHITECTURE.md) · [Security model](docs/SECURITY_MODEL.md) ·
[Lab file](docs/LAB_FILE.md) · [Rules](docs/RULES.md) · [Adapters](docs/ADAPTERS.md) ·
[Benchmarks](docs/BENCHMARKS.md) · [Research](docs/RESEARCH.md) ·
[Contributing](CONTRIBUTING.md) · [Security policy](SECURITY.md) ·
[Changelog](CHANGELOG.md) · [Progress](PROGRESS.md)

## Licence

Apache-2.0. See [LICENSE](LICENSE), [NOTICE](NOTICE) and
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). One dependency, pglast, is
GPL-3.0-or-later; the notices file explains what that means for redistribution.
