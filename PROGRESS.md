# PROGRESS

## Current objective

Release Lockdrill 0.1.0b1 (the "MigrationLab" brief) as a public beta at
github.com/velutinous/lockdrill, with the source, CI, a release with tested
artifacts and checksums, and static demo reports on GitHub Pages.

## Completed

- Research: alternatives (squawk, eugene, pgfence, pgroll), the lock-queue
  problem, PostgreSQL supported versions, golang-migrate driver semantics,
  and a name check. See docs/RESEARCH.md.
- Core pipeline (`lockdrill rehearse`): Docker or guarded DSN provisioning,
  baseline schema, deterministic synthetic data, template copies,
  concurrent workload, lock observer, statement-by-statement executor with
  golang-migrate semantics, invariants, app checks (SQL and command),
  automatic checks, failure-state recovery, three recovery paths, reports
  (JSON, HTML timeline, Markdown, raw ops), cancellation, deadline, cleanup.
- 16 static rules on the libpg_query parse tree, cross-checked against observations.
- Commands: lint, bench, view, cleanup, doctor, init, import-schema (with redaction).
- Sample app (orders, v1/v2) and five scenarios: blocking, lock queue,
  rename, staged alternative, failed migration with recovery.
- Docs: README, architecture, security model, lab file, rules, adapters,
  benchmarks, research, contributing, security policy, changelog,
  third-party notices. Licence: Apache-2.0.
- CI workflow: ruff and unit tests on 3.11–3.13; integration on postgres
  15/17/19; wheel clean-install test; container plus compose test; demo reports.

- Demo: docs/demo/lockdrill-demo.mp4 (a real run of scenario 2, terminal
  replayed at 4x, then its report) and a static Pages site in docs/
  (index.html plus the five unedited example reports).
- Release assets: wheel, sdist, demo-reports zip and SHA256SUMS.
- Launch-post drafts written for Luca's review (not posted).
- Published on 2026-12-07 through Chrome: repository
  https://github.com/velutinous/lockdrill, GitHub Pages demo
  https://velutinous.github.io/lockdrill/ and the v0.1.0b1 pre-release
  https://github.com/velutinous/lockdrill/releases/tag/v0.1.0b1 with the
  wheel, sdist, demo-reports zip and SHA256SUMS (GitHub's asset digests
  match the checksums).

## Important decisions

| Decision | Why |
|---|---|
| Renamed MigrationLab → Lockdrill | GitHub has same-name, same-idea repos (Maheshsiddu29/MigrationLab, harsha711/MigrationLab) and a `migrationlab` account. "lockdrill" was free on GitHub, PyPI and npm on 2026-12-07. |
| Python + psycopg 3 + pglast | psycopg gives COPY, cancellation and per-connection timeouts. pglast is the real PostgreSQL parser, so splitting and rules match PostgreSQL. |
| golang-migrate as the first framework | Plain SQL files are analysable, and the driver semantics (implicit transaction, dirty flag, `force`) are simple and documented. |
| Statement-by-statement execution with framework boundaries | Makes per-statement locks, timings and rewrites visible without changing atomicity. |
| Sampling observer (50 ms) | Portable, no extensions or superuser needed. Resolution is stated in every report. |
| Four separate result buckets | The brief asks to separate static, observed, passed and inconclusive. Unconfirmed static findings become "inconclusive", never "safe". |
| Template database copies for recovery paths | Each path is independent, and nothing is regenerated. |
| DSN mode refuses servers with other databases | "Do not connect to production." The heuristic is that a disposable server has no other databases. |
| Apache-2.0 | Permissive, and compatible with depending on the GPL-3.0 pglast. The notice explains the redistribution effect. |

## Test results (local, 7 December 2026)

- Unit: 78 passed (`pytest -m "not integration"`).
- Integration on postgres:17 (Docker): 10 passed (re-run after the last code change, 150 s). They cover the five
  scenarios, the lock_timeout variant, transactional rollback of a failed
  file, SIGINT cancellation (exit 130, no containers left), total timeout
  (exit 124), and DSN-mode guards with password redaction.
- Clean wheel install in a fresh venv: `init`, `lint` and `rehearse` of the starter lab pass.
- Bench: five runs of scenario 1; spread in docs/BENCHMARKS.md.
- **Not run locally:** the container image build (Docker Hub rate-limited
  this machine's anonymous pulls of python:3.13-slim) and integration tests
  on postgres 15/19. CI covers both.
- CI on GitHub (run 2, commit 52ee688): all 9 jobs passed: unit tests on
  Python 3.11/3.12/3.13, integration on postgres 15/17/19, clean wheel
  install, container image build plus compose run, all five demo scenarios.
- The released wheel, downloaded from the release URL into a fresh venv,
  installs and `lockdrill doctor` passes.

## Remaining blockers

None for the beta.

## Next concrete action

Collect feedback on false results from the beta, then start the Flyway
adapter (backlog item 1).

## Backlog (bounded)

1. Flyway and dbmate adapters.
2. `lockdrill comment` for PR comments.
3. EXPLAIN plan diffs for workload queries.
4. Event-based lock capture to complement sampling.
5. PyPI publication after the beta.
