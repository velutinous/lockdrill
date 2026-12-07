# Changelog

All notable changes are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[semantic versioning](https://semver.org/) (pre-1.0: minor versions may break the lab file format).

## [Unreleased]

## [0.1.0b1] - 2026-12-07

First public beta.

### Added
- `lockdrill rehearse`: provisions a disposable PostgreSQL (Docker, or a
  guarded existing server via `--dsn-env`), loads deterministic synthetic
  data, runs the pending migrations under a concurrent workload while sampling
  locks, then runs invariant and app checks before and after, rehearses
  recovery of a failed migration, and rehearses the transaction, down and
  restore recovery paths separately.
- Reports: `report.json`, a self-contained HTML timeline viewer,
  `report.md` for PR comments, and raw `workload.jsonl`. Results are split
  into observed problems, static risk indicators, successful checks and
  inconclusive results, with notes on interpretation.
- golang-migrate adapter that mirrors the driver's transaction and
  `schema_migrations` (dirty flag) behaviour. Documented adapter protocol.
- 16 static rules (LD001–LD015, LD101) on the libpg_query parse tree.
- `lint`, `bench`, `view`, `cleanup`, `doctor`, `init` and `import-schema` commands.
- Container image and `compose.yaml`; sample "orders" app (v1 and v2) and
  five demo scenarios.
- CI: lint, unit tests on Python 3.11–3.13, integration tests on PostgreSQL
  15, 17 and 19, clean-wheel install test, container test, demo reports.

[Unreleased]: https://github.com/velutinous/lockdrill/compare/v0.1.0b1...HEAD
[0.1.0b1]: https://github.com/velutinous/lockdrill/releases/tag/v0.1.0b1
