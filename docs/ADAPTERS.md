# Migration framework adapters

Lockdrill 0.1 ships one adapter, `golang-migrate`. An adapter has four jobs:

1. **Discover** migrations in a directory → `list[Migration(version, name, up_path, down_path)]`.
2. **Plan** one migration in a direction → `Plan(units=[Unit(statements, transactional)], mode, warnings)`,
   reproducing exactly how the framework executes the file (one transaction? one per statement?
   does it split with a parser or on `;`?).
3. **Track versions** the way the framework does (`tracking_sql`, `set_version_sql`, `read_version_sql`),
   so a failed rehearsal leaves the same "dirty" state the real tool would.
4. **Warn** about framework-specific traps through `Plan.warnings` (rule ids ≥ LD100), for example
   LD101 for golang-migrate's textual `;` split.

```python
class MigrationAdapter(Protocol):
    name: str
    def discover(self, directory: Path) -> list[Migration]: ...
    def plan(self, migration: Migration, direction: str = "up") -> Plan: ...
    def tracking_sql(self) -> list[str]: ...
    def set_version_sql(self, version: int | None, dirty: bool) -> list[tuple[str, tuple]]: ...
    def read_version_sql(self) -> str: ...
```

Register the class in `get_adapter()` in `src/lockdrill/adapters/__init__.py`, and add unit tests
modelled on `tests/test_adapter.py` plus one integration test that rehearses a failing migration
(the dirty-state behaviour is where frameworks differ most).

## Candidates

| Framework | Notes for an adapter |
|---|---|
| Flyway (SQL migrations) | `V<ver>__<desc>.sql`, `flyway_schema_history`; per-script transaction by default; `executeInTransaction` override per script. Undo (`U`) scripts are a paid feature, so the down path is usually unsupported. |
| dbmate | `-- migrate:up` / `-- migrate:down` sections in one file; `transaction:false` option; `schema_migrations(version)`. |
| Alembic | Python migrations: an adapter would run `alembic upgrade --sql` (offline mode) to get SQL, and could not observe Python-side logic. |
| Rails | `strong_migrations` already covers static checks. An adapter would use `db:migrate` with a SQL log. |
