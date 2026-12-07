"""Lab file (lockdrill.yaml) loading and validation."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .errors import ConfigError

DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$")
SAFE_SETTING_RE = re.compile(r"^[a-z_][a-z0-9_.]*$")
SAFE_VALUE_RE = re.compile(r"^[A-Za-z0-9_.:+\-/ ]{1,64}$")


def parse_duration(value: Any, what: str) -> float:
    """Parse '250ms', '2s', '5m', '1h' or a number of seconds into seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value < 0:
            raise ConfigError(f"{what} must not be negative")
        return float(value)
    if isinstance(value, str):
        m = DURATION_RE.match(value)
        if m:
            n = float(m.group(1))
            unit = m.group(2) or "s"
            return n * {"ms": 0.001, "s": 1, "m": 60, "h": 3600}[unit]
    raise ConfigError(f"{what}: expected a duration like '500ms', '2s' or '5m', got {value!r}")


def _expect(d: Any, kind: type, what: str):
    if not isinstance(d, kind):
        raise ConfigError(f"{what} must be a {kind.__name__}, got {type(d).__name__}")
    return d


def _keys(d: dict, allowed: set[str], what: str):
    extra = set(d) - allowed
    if extra:
        raise ConfigError(f"{what}: unknown key(s) {', '.join(sorted(extra))}; allowed: {', '.join(sorted(allowed))}")


@dataclass
class PostgresConfig:
    image: str = "postgres:17"
    settings: dict[str, str] = field(default_factory=dict)
    dsn_env: str | None = None  # use an existing disposable server instead of Docker
    startup_timeout: float = 60.0
    memory: str | None = "1g"
    cpus: str | None = "2"


@dataclass
class MigrationsConfig:
    framework: str = "golang-migrate"
    dir: Path = Path("migrations")
    current: int | None = None  # version the baseline schema corresponds to
    target: int | None = None
    options: dict[str, Any] = field(default_factory=dict)


@dataclass
class WorkloadOp:
    name: str
    sql: str
    weight: float = 1.0
    params: dict[str, dict] = field(default_factory=dict)
    kind: str = "read"  # read | write (for reporting)
    hold: float = 0.0  # keep the transaction open this long after the statement (simulates long readers)
    dedicated: bool = False  # run on its own extra client, back to back, instead of in the weighted mix


@dataclass
class WorkloadConfig:
    clients: int = 4
    warmup: float = 2.0
    cooldown: float = 2.0
    statement_timeout: float = 5.0
    think_time: float = 0.005
    operations: list[WorkloadOp] = field(default_factory=list)
    seed: int = 1


@dataclass
class AppConfig:
    name: str
    role: str  # previous | next
    checks: Path | None = None
    command: list[str] | None = None
    timeout: float = 60.0


@dataclass
class InvariantConfig:
    name: str
    sql: str
    expect: Any = 0
    when: str = "after"  # before | after | both


@dataclass
class LimitsConfig:
    total_timeout: float = 600.0
    statement_timeout: float = 300.0
    lock_timeout: float | None = None  # applied to the migration session when set
    max_lock_wait: float = 0.5  # a workload query blocked longer than this is an observed problem
    sample_interval: float = 0.05


@dataclass
class RedactionConfig:
    patterns: list[dict] = field(default_factory=list)  # {pattern, replacement}
    sql_literals: bool = False


@dataclass
class LabConfig:
    name: str
    root: Path
    postgres: PostgresConfig
    migrations: MigrationsConfig
    schema: Path | None
    dataset: dict
    workload: WorkloadConfig
    apps: list[AppConfig]
    invariants: list[InvariantConfig]
    recovery: list[str]
    limits: LimitsConfig
    redaction: RedactionConfig
    raw: dict = field(repr=False, default_factory=dict)

    def path(self, p: str | Path) -> Path:
        p = Path(p)
        return p if p.is_absolute() else (self.root / p)


RECOVERY_PATHS = ("transaction", "down", "restore")


def deep_merge(base: dict, over: dict) -> dict:
    """Mappings merge recursively; lists and scalars from ``over`` replace ``base``."""
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _read_yaml(path: Path, seen: tuple = ()) -> dict:
    if not path.is_file():
        raise ConfigError(f"lab file not found: {path}")
    if path.resolve() in seen:
        raise ConfigError(f"extends loop at {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path}: invalid YAML: {exc}") from exc
    _expect(raw, dict, str(path))
    parent = raw.pop("extends", None)
    if parent:
        base = _read_yaml((path.parent / parent).resolve(), seen + (path.resolve(),))
        raw = deep_merge(base, raw)
    return raw


def load_config(path: str | Path) -> LabConfig:
    """Load a lab file. ``extends: other.yaml`` merges another file first; every relative
    path is resolved from the directory of the file that was loaded."""
    path = Path(path)
    if path.is_dir():
        path = path / "lockdrill.yaml"
    raw = _read_yaml(path)
    return parse_config(raw, path.parent.resolve())


def parse_config(raw: dict, root: Path) -> LabConfig:
    _expect(raw, dict, "lab file")
    _keys(
        raw,
        {"version", "name", "postgres", "migrations", "schema", "dataset", "workload", "apps", "invariants", "recovery", "limits", "redaction"},
        "lab file",
    )
    if raw.get("version", 1) != 1:
        raise ConfigError("only lab file version 1 is supported")
    name = str(raw.get("name") or root.name)

    # postgres
    pg_raw = _expect(raw.get("postgres") or {}, dict, "postgres")
    _keys(pg_raw, {"image", "settings", "dsn_env", "startup_timeout", "memory", "cpus"}, "postgres")
    settings = {}
    for k, v in (_expect(pg_raw.get("settings") or {}, dict, "postgres.settings")).items():
        if not SAFE_SETTING_RE.match(str(k)) or not SAFE_VALUE_RE.match(str(v)):
            raise ConfigError(f"postgres.settings: unsafe setting {k}={v!r}")
        settings[str(k)] = str(v)
    image = str(pg_raw.get("image", "postgres:17"))
    if not re.match(r"^[A-Za-z0-9._/:@-]+$", image):
        raise ConfigError(f"postgres.image looks invalid: {image!r}")
    pg = PostgresConfig(
        image=image,
        settings=settings,
        dsn_env=pg_raw.get("dsn_env"),
        startup_timeout=parse_duration(pg_raw.get("startup_timeout", 60), "postgres.startup_timeout"),
        memory=pg_raw.get("memory", "1g"),
        cpus=str(pg_raw["cpus"]) if pg_raw.get("cpus") is not None else "2",
    )

    m_raw = _expect(raw.get("migrations") or {}, dict, "migrations")
    _keys(m_raw, {"framework", "dir", "current", "target", "multi_statement", "table"}, "migrations")
    options = {k: m_raw[k] for k in ("multi_statement", "table") if k in m_raw}
    migrations = MigrationsConfig(
        framework=str(m_raw.get("framework", "golang-migrate")),
        dir=Path(m_raw.get("dir", "migrations")),
        current=m_raw.get("current"),
        target=m_raw.get("target"),
        options=options,
    )
    for k in ("current", "target"):
        v = getattr(migrations, k)
        if v is not None and (not isinstance(v, int) or v < 0):
            raise ConfigError(f"migrations.{k} must be a non-negative integer")

    dataset = _expect(raw.get("dataset") or {"tables": {}}, dict, "dataset")

    w_raw = _expect(raw.get("workload") or {}, dict, "workload")
    _keys(w_raw, {"clients", "warmup", "cooldown", "statement_timeout", "think_time", "operations", "seed"}, "workload")
    ops = []
    for i, o in enumerate(w_raw.get("operations") or []):
        _expect(o, dict, f"workload.operations[{i}]")
        _keys(o, {"name", "sql", "weight", "params", "kind", "hold", "dedicated"}, f"workload.operations[{i}]")
        if not o.get("name") or not o.get("sql"):
            raise ConfigError(f"workload.operations[{i}] needs name and sql")
        kind = o.get("kind", "read")
        if kind not in ("read", "write"):
            raise ConfigError(f"workload.operations[{i}].kind must be read or write")
        weight = float(o.get("weight", 1))
        if weight <= 0:
            raise ConfigError(f"workload.operations[{i}].weight must be positive")
        ops.append(WorkloadOp(name=str(o["name"]), sql=str(o["sql"]), weight=weight, params=dict(o.get("params") or {}), kind=kind, hold=parse_duration(o.get("hold", 0), f"workload.operations[{i}].hold"), dedicated=bool(o.get("dedicated", False))))
    clients = int(w_raw.get("clients", 4))
    if not 0 <= clients <= 64:
        raise ConfigError("workload.clients must be between 0 and 64")
    workload = WorkloadConfig(
        clients=clients if ops else 0,
        warmup=parse_duration(w_raw.get("warmup", 2), "workload.warmup"),
        cooldown=parse_duration(w_raw.get("cooldown", 2), "workload.cooldown"),
        statement_timeout=parse_duration(w_raw.get("statement_timeout", 5), "workload.statement_timeout"),
        think_time=parse_duration(w_raw.get("think_time", 0.005), "workload.think_time"),
        operations=ops,
        seed=int(w_raw.get("seed", 1)),
    )

    apps = []
    seen = set()
    for i, a in enumerate(raw.get("apps") or []):
        _expect(a, dict, f"apps[{i}]")
        _keys(a, {"name", "role", "checks", "command", "timeout"}, f"apps[{i}]")
        if not a.get("name"):
            raise ConfigError(f"apps[{i}] needs a name")
        if a["name"] in seen:
            raise ConfigError(f"duplicate app name {a['name']!r}")
        seen.add(a["name"])
        role = a.get("role", "next")
        if role not in ("previous", "next"):
            raise ConfigError(f"apps[{i}].role must be previous or next")
        if not a.get("checks") and not a.get("command"):
            raise ConfigError(f"apps[{i}] needs checks (SQL file) or command")
        cmd = a.get("command")
        if cmd is not None and (not isinstance(cmd, list) or not all(isinstance(x, str) for x in cmd) or not cmd):
            raise ConfigError(f"apps[{i}].command must be a non-empty list of strings (no shell)")
        apps.append(
            AppConfig(
                name=str(a["name"]),
                role=role,
                checks=Path(a["checks"]) if a.get("checks") else None,
                command=cmd,
                timeout=parse_duration(a.get("timeout", 60), f"apps[{i}].timeout"),
            )
        )

    invariants = []
    for i, inv in enumerate(raw.get("invariants") or []):
        _expect(inv, dict, f"invariants[{i}]")
        _keys(inv, {"name", "sql", "expect", "when"}, f"invariants[{i}]")
        if not inv.get("name") or not inv.get("sql"):
            raise ConfigError(f"invariants[{i}] needs name and sql")
        when = inv.get("when", "after")
        if when not in ("before", "after", "both"):
            raise ConfigError(f"invariants[{i}].when must be before, after or both")
        invariants.append(InvariantConfig(name=str(inv["name"]), sql=str(inv["sql"]), expect=inv.get("expect", 0), when=when))

    recovery = raw.get("recovery", list(RECOVERY_PATHS))
    if isinstance(recovery, dict):
        recovery = recovery.get("paths", list(RECOVERY_PATHS))
    for r in recovery:
        if r not in RECOVERY_PATHS:
            raise ConfigError(f"recovery: unknown path {r!r}; choose from {', '.join(RECOVERY_PATHS)}")

    l_raw = _expect(raw.get("limits") or {}, dict, "limits")
    _keys(l_raw, {"total_timeout", "statement_timeout", "lock_timeout", "sample_interval", "max_lock_wait"}, "limits")
    limits = LimitsConfig(
        total_timeout=parse_duration(l_raw.get("total_timeout", 600), "limits.total_timeout"),
        statement_timeout=parse_duration(l_raw.get("statement_timeout", 300), "limits.statement_timeout"),
        lock_timeout=parse_duration(l_raw["lock_timeout"], "limits.lock_timeout") if l_raw.get("lock_timeout") is not None else None,
        sample_interval=parse_duration(l_raw.get("sample_interval", 0.05), "limits.sample_interval"),
        max_lock_wait=parse_duration(l_raw.get("max_lock_wait", 0.5), "limits.max_lock_wait"),
    )
    if limits.sample_interval < 0.01:
        raise ConfigError("limits.sample_interval must be at least 10ms")

    r_raw = _expect(raw.get("redaction") or {}, dict, "redaction")
    _keys(r_raw, {"patterns", "sql_literals"}, "redaction")
    pats = []
    for i, p in enumerate(r_raw.get("patterns") or []):
        if isinstance(p, str):
            p = {"pattern": p}
        _expect(p, dict, f"redaction.patterns[{i}]")
        try:
            re.compile(p["pattern"])
        except (re.error, KeyError) as exc:
            raise ConfigError(f"redaction.patterns[{i}]: invalid pattern: {exc}") from exc
        pats.append({"pattern": p["pattern"], "replacement": p.get("replacement", "[redacted]")})
    redaction = RedactionConfig(patterns=pats, sql_literals=bool(r_raw.get("sql_literals", False)))

    return LabConfig(
        name=name,
        root=root,
        postgres=pg,
        migrations=migrations,
        schema=Path(raw["schema"]) if raw.get("schema") else None,
        dataset=dataset,
        workload=workload,
        apps=apps,
        invariants=invariants,
        recovery=list(recovery),
        limits=limits,
        redaction=redaction,
        raw=raw,
    )
