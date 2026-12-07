"""Contract checks: exercise one app version's real queries against DATABASE_URL.

Runs inside a transaction that is always rolled back, prints one line per check
and exits 1 if any check fails. Lockdrill runs this before and after the migration.

    DATABASE_URL=postgresql://... python -m orders_app.contract --version v1
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid

import psycopg

from .repository import Repository


def run(dsn: str, version: str) -> int:
    failures = 0
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        conn.execute("SET statement_timeout = 10000")
        repo = Repository(conn, version)
        state: dict = {}

        def check(name, fn, needs=()):
            nonlocal failures
            missing = [k for k in needs if k not in state]
            if missing:
                failures += 1
                print(f"SKIP {name}: needs an earlier check that failed")
                return
            try:
                with conn.transaction():  # savepoint per check
                    fn()
                print(f"PASS {name}")
            except Exception as exc:  # noqa: BLE001 - report every failure
                failures += 1
                msg = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
                print(f"FAIL {name}: {msg}")

        with conn.transaction(force_rollback=True):
            check("sign up", lambda: state.update(cid=repo.sign_up("Contract Test", f"contract-{uuid.uuid4().hex[:8]}@example.test")))
            check("read customer", lambda: _expect(repo.customer(state["cid"])["name"] == "Contract Test"), needs=["cid"])
            check("rename customer", lambda: (repo.rename(state["cid"], "Renamed Test"), _expect(repo.customer(state["cid"])["name"] == "Renamed Test")), needs=["cid"])
            check("place order", lambda: state.update(oid=repo.place_order(state["cid"], 4200)), needs=["cid"])
            check("view order", lambda: _expect(repo.order(state["oid"])["customer"] == "Renamed Test"), needs=["oid"])
            check("mark paid", lambda: repo.mark_paid(state["oid"]), needs=["oid"])
            check("recent orders", lambda: _expect(len(repo.recent_orders(state["cid"])) == 1), needs=["cid", "oid"])
    return 1 if failures else 0


def _expect(cond: bool) -> None:
    if not cond:
        raise AssertionError("unexpected result")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", choices=["v1", "v2"], required=True)
    args = ap.parse_args()
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        print("DATABASE_URL is not set", file=sys.stderr)
        sys.exit(2)
    sys.exit(run(dsn, args.version))


if __name__ == "__main__":
    main()
