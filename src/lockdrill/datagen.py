"""Deterministic synthetic data.

A dataset profile lists tables in load order, a row count and a generator per
column. The same profile and seed always produce the same rows, and Lockdrill
records a SHA-256 fingerprint of the generated values so two rehearsals can be
shown to have used identical data.

No generator reads from any real database: synthetic data is the only input.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import random
import time
import uuid
import zlib
from typing import Any, Callable

import psycopg
from psycopg import sql

from .errors import ConfigError

FIRST = (
    "Ada Alan Amira Ana Ben Chen Dara Eli Emre Femi Grace Hana Ida Ines Ivan Jun Kai Lena Leo Luca "
    "Maya Mei Nia Noah Omar Pia Priya Ravi Rosa Sam Sara Tariq Uma Vera Wei Yara Yusuf Zane Zoe"
).split()
LAST = (
    "Abbott Achebe Baker Costa Dubois Evans Fischer Garcia Haddad Ito Jensen Khan Kowalski Larsen "
    "Mendes Murphy Nakamura Novak Okafor Patel Quinn Rossi Sato Schmidt Silva Tanaka Usman Varga "
    "Walsh Weber Xu Yilmaz Zhang Zimmer"
).split()
WORDS = (
    "amber anchor apple arrow basil beacon birch bolt cable canyon cedar cobalt comet copper coral "
    "delta ember fable falcon fern flint forge garnet glacier harbor hazel indigo iris jade juniper "
    "kernel lagoon lantern lilac linen maple marble meadow nickel oasis onyx orbit pebble pine prism "
    "quartz raven reef ridge saffron sage slate spruce summit tidal timber topaz umber velvet willow"
).split()

GENERATORS = {"int", "float", "choice", "bool", "text", "name", "email", "uuid", "timestamp", "date", "ref", "sequence", "const", "pattern"}


def _rng(seed: int, *parts: str) -> random.Random:
    h = zlib.crc32("/".join(parts).encode()) & 0xFFFFFFFF
    return random.Random((seed * 1_000_003) ^ h)


def _parse_time(v: Any, what: str) -> dt.datetime:
    if isinstance(v, dt.datetime):
        return v if v.tzinfo else v.replace(tzinfo=dt.timezone.utc)
    if isinstance(v, dt.date):
        return dt.datetime(v.year, v.month, v.day, tzinfo=dt.timezone.utc)
    try:
        t = dt.datetime.fromisoformat(str(v))
    except ValueError as exc:
        raise ConfigError(f"{what}: invalid date/time {v!r}") from exc
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def make_generator(spec: dict, rng: random.Random, keys: dict[str, list], what: str) -> Callable[[int], Any]:
    """Return f(row_number) -> value for one column spec."""
    if not isinstance(spec, dict) or "gen" not in spec:
        raise ConfigError(f"{what}: expected a mapping with 'gen'")
    g = spec["gen"]
    if g not in GENERATORS:
        raise ConfigError(f"{what}: unknown generator {g!r}; choose from {', '.join(sorted(GENERATORS))}")
    nulls = float(spec.get("null_fraction", 0))
    if not 0 <= nulls <= 1:
        raise ConfigError(f"{what}: null_fraction must be between 0 and 1")

    if g == "int":
        lo, hi = int(spec.get("min", 0)), int(spec.get("max", 1_000_000))
        if lo > hi:
            raise ConfigError(f"{what}: min > max")
        base = lambda n: rng.randint(lo, hi)  # noqa: E731
    elif g == "float":
        lo, hi = float(spec.get("min", 0)), float(spec.get("max", 1))
        dec = int(spec.get("decimals", 2))
        base = lambda n: round(rng.uniform(lo, hi), dec)  # noqa: E731
    elif g == "choice":
        values = list(spec.get("values") or [])
        if not values:
            raise ConfigError(f"{what}: choice needs values")
        weights = spec.get("weights")
        if weights is not None and len(weights) != len(values):
            raise ConfigError(f"{what}: weights must match values")
        base = lambda n: rng.choices(values, weights=weights)[0]  # noqa: E731
    elif g == "bool":
        p = float(spec.get("p", 0.5))
        base = lambda n: rng.random() < p  # noqa: E731
    elif g == "text":
        lo, hi = spec.get("words", [2, 6])
        base = lambda n: " ".join(rng.choice(WORDS) for _ in range(rng.randint(int(lo), int(hi))))  # noqa: E731
    elif g == "name":
        base = lambda n: f"{rng.choice(FIRST)} {rng.choice(LAST)}"  # noqa: E731
    elif g == "email":
        domain = str(spec.get("domain", "example.test"))
        if not domain.endswith((".test", ".example", ".invalid")) and domain not in ("example.com", "example.org", "example.net"):
            raise ConfigError(f"{what}: email domain must be a reserved example domain (RFC 2606), got {domain!r}")
        base = lambda n: f"{rng.choice(FIRST).lower()}.{rng.choice(LAST).lower()}{n}@{domain}"  # noqa: E731
    elif g == "uuid":
        base = lambda n: uuid.UUID(int=rng.getrandbits(128), version=4)  # noqa: E731
    elif g in ("timestamp", "date"):
        start = _parse_time(spec.get("start", "2024-01-01"), what)
        end = _parse_time(spec.get("end", "2026-01-01"), what)
        span = (end - start).total_seconds()
        if span < 0:
            raise ConfigError(f"{what}: start is after end")
        if g == "timestamp":
            base = lambda n: start + dt.timedelta(seconds=int(rng.random() * span))  # noqa: E731
        else:
            base = lambda n: (start + dt.timedelta(seconds=int(rng.random() * span))).date()  # noqa: E731
    elif g == "ref":
        key = f"{spec.get('table')}.{spec.get('column', 'id')}"
        if key not in keys:
            raise ConfigError(f"{what}: ref to {key} but that table is not generated earlier in the profile")
        pool = keys[key]
        if not pool:
            raise ConfigError(f"{what}: ref to {key} but it has no rows")
        base = lambda n: pool[rng.randrange(len(pool))]  # noqa: E731
    elif g == "sequence":
        start_at = int(spec.get("start", 1))
        base = lambda n: start_at + n  # noqa: E731
    elif g == "const":
        value = spec.get("value")
        base = lambda n: value  # noqa: E731
    else:  # pattern
        fmt = str(spec.get("format", "{n}"))
        lo, hi = int(spec.get("min", 1)), int(spec.get("max", 1_000_000))
        base = lambda n: fmt.format(n=rng.randint(lo, hi), row=n)  # noqa: E731

    if nulls:
        return lambda n: None if rng.random() < nulls else base(n)
    return base


def validate_profile(profile: dict) -> None:
    tables = profile.get("tables") or {}
    if not isinstance(tables, dict):
        raise ConfigError("dataset.tables must be a mapping of table name to spec")
    seen: set[str] = set()
    for t, spec in tables.items():
        if not isinstance(spec, dict):
            raise ConfigError(f"dataset.tables.{t} must be a mapping")
        rows = spec.get("rows", 0)
        if not isinstance(rows, int) or rows < 0 or rows > 50_000_000:
            raise ConfigError(f"dataset.tables.{t}.rows must be an integer between 0 and 50,000,000")
        for c, cs in (spec.get("columns") or {}).items():
            if not isinstance(cs, dict) or cs.get("gen") not in GENERATORS:
                raise ConfigError(f"dataset.tables.{t}.columns.{c}: unknown or missing gen")
            if cs.get("gen") == "ref" and cs.get("table") not in seen:
                raise ConfigError(f"dataset.tables.{t}.columns.{c}: ref table {cs.get('table')!r} must be listed earlier")
        seen.add(t)


def _ident(name: str) -> sql.Composable:
    parts = name.split(".")
    return sql.SQL(".").join(sql.Identifier(p) for p in parts)


def load_dataset(conn: psycopg.Connection, profile: dict, cancel=None) -> dict:
    """Generate and COPY every table. Returns per-table row counts and fingerprints."""
    validate_profile(profile)
    seed = int(profile.get("seed", 42))
    keys: dict[str, list] = {}
    summary: dict[str, Any] = {"seed": seed, "tables": {}}
    overall = hashlib.sha256()
    for table, spec in (profile.get("tables") or {}).items():
        rows = int(spec.get("rows", 0))
        cols = spec.get("columns") or {}
        names = list(cols)
        gens = [make_generator(cols[c], _rng(seed, table, c), keys, f"dataset.tables.{table}.columns.{c}") for c in names]
        digest = hashlib.sha256()
        t0 = time.monotonic()
        with conn.cursor() as cur:
            if names:
                stmt = sql.SQL("COPY {} ({}) FROM STDIN").format(_ident(table), sql.SQL(", ").join(sql.Identifier(c) for c in names))
                with cur.copy(stmt) as cp:
                    for n in range(rows):
                        if cancel is not None and n % 5000 == 0:
                            cancel.check()
                        row = tuple(g(n) for g in gens)
                        digest.update(repr(row).encode())
                        cp.write_row(row)
            elif rows:
                cur.execute(sql.SQL("INSERT INTO {} SELECT FROM generate_series(1, %s)").format(_ident(table)), (rows,))
        conn.commit()
        # Collect keys that later tables may reference: every column named in a ref.
        for other in (profile.get("tables") or {}).values():
            for cs in (other.get("columns") or {}).values():
                if cs.get("gen") == "ref" and cs.get("table") == table:
                    col = cs.get("column", "id")
                    k = f"{table}.{col}"
                    if k not in keys:
                        q = sql.SQL("SELECT {} FROM {} ORDER BY 1").format(sql.Identifier(col), _ident(table))
                        keys[k] = [r[0] for r in conn.execute(q)]
        fp = digest.hexdigest()
        overall.update(fp.encode())
        summary["tables"][table] = {"rows": rows, "fingerprint": fp[:16], "seconds": round(time.monotonic() - t0, 3)}
    summary["fingerprint"] = overall.hexdigest()[:16]
    return summary


def param_generators(params: dict, seed: int, keys: dict[str, list], what: str) -> dict[str, Callable[[int], Any]]:
    out = {}
    for name, spec in (params or {}).items():
        out[name] = make_generator(spec, _rng(seed, what, name), keys, f"{what}.params.{name}")
    return out
