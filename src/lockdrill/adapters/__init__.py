"""Migration framework adapters.

An adapter turns a framework's migration files into an execution plan that
Lockdrill can run statement by statement while keeping the framework's
semantics (transaction boundaries, version bookkeeping, failure state).

To add a framework, implement :class:`MigrationAdapter` and register it in
``ADAPTERS``. See docs/ADAPTERS.md.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ..sqlsplit import Statement


@dataclass
class Migration:
    version: int
    name: str
    up_path: Path
    down_path: Path | None = None

    @property
    def label(self) -> str:
        return f"{self.version}_{self.name}"


@dataclass
class Unit:
    """Statements that run together. ``transactional`` units are wrapped in BEGIN/COMMIT."""

    statements: list[Statement]
    transactional: bool


@dataclass
class Plan:
    migration: Migration
    direction: str  # "up" or "down"
    units: list[Unit]
    mode: str  # human description of how the framework executes the file
    warnings: list[dict] = field(default_factory=list)  # adapter-level static findings

    @property
    def statements(self) -> list[Statement]:
        return [s for u in self.units for s in u.statements]

    @property
    def fully_transactional(self) -> bool:
        return all(u.transactional for u in self.units) and len(self.units) == 1


class MigrationAdapter(Protocol):
    name: str

    def discover(self, directory: Path) -> list[Migration]:
        """Return migrations sorted by version."""

    def plan(self, migration: Migration, direction: str = "up") -> Plan:
        """Return how the framework would execute the file."""

    def tracking_sql(self) -> list[str]:
        """SQL that creates the framework's bookkeeping table if missing."""

    def set_version_sql(self, version: int | None, dirty: bool) -> list[tuple[str, tuple]]:
        """Statements that record the version the way the framework does."""

    def read_version_sql(self) -> str:
        """Query returning (version, dirty) or no rows."""


def get_adapter(name: str, options: dict | None = None) -> MigrationAdapter:
    from .golang_migrate import GolangMigrateAdapter

    adapters = {"golang-migrate": GolangMigrateAdapter}
    if name not in adapters:
        from ..errors import ConfigError

        raise ConfigError(f"unknown migration framework {name!r}; supported: {', '.join(adapters)}")
    return adapters[name](**(options or {}))
