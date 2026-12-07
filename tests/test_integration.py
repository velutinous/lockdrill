"""End-to-end rehearsals against real PostgreSQL containers.

Run with:  pytest -m integration   (needs Docker; pulls the image in $LOCKDRILL_TEST_IMAGE, default postgres:17)
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import psycopg
import pytest

from lockdrill.config import load_config
from lockdrill.errors import SafetyError
from lockdrill.provision import DockerServer, ExistingServer, cleanup_containers
from lockdrill.rehearse import run_rehearsal
from lockdrill.report import build_report

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples" / "orders"
IMAGE = os.environ.get("LOCKDRILL_TEST_IMAGE", "postgres:17")
SCALE = float(os.environ.get("LOCKDRILL_TEST_SCALE", "0.5"))


def lab(name: str, **overrides):
    cfg = load_config(EXAMPLES / f"{name}.yaml")
    cfg.postgres.image = IMAGE
    for t in cfg.dataset["tables"].values():
        t["rows"] = max(100, int(t["rows"] * SCALE))
    for k, v in overrides.items():
        obj, attr = k.split("__")
        setattr(getattr(cfg, obj), attr, v)
    return cfg


def rehearse(cfg, **kw):
    data = run_rehearsal(cfg, log=lambda m: None, **kw)
    rep = build_report(data)
    assert rep["status"] == "complete", rep.get("error")
    return rep


def titles(items):
    return " | ".join(i["title"] for i in items)


def no_containers_left():
    cp = subprocess.run(["docker", "ps", "-a", "--filter", "label=io.lockdrill=1", "--format", "{{.Names}}"], capture_output=True, text=True)
    return cp.stdout.strip() == ""


@pytest.fixture(autouse=True)
def _clean():
    yield
    cleanup_containers()


def test_blocking_index_is_observed():
    rep = rehearse(lab("1-blocking"))
    held = {(h["relation"], h["mode"]) for h in rep["observer"]["held"]}
    assert ("public.orders", "ShareLock") in held, held
    (st,) = rep["analysis"]["statements"]
    assert st["status"] == "ok"
    static = rep["static"][0]
    assert static["rule"] == "LD001"
    # Writers that overlapped the build waited for it; the observer saw them blocked by the migration.
    waits = [w for w in rep["observer"]["waits"] if "lockdrill-migration" in w["blocked_by"]]
    assert waits, "no workload session was seen waiting on the migration"
    assert any(w["query"].lstrip().upper().startswith(("INSERT", "UPDATE")) for w in waits)
    assert rep["analysis"]["passed"] and any(r["path"] == "down" and r["status"] == "passed" for r in rep["recovery"])
    assert any(r["path"] == "restore" and r["status"] == "passed" for r in rep["recovery"])
    assert any(r["path"] == "transaction" and r["status"] == "passed" for r in rep["recovery"])
    assert no_containers_left()


def test_lock_queue_stalls_traffic():
    rep = rehearse(lab("2-lock-queue"))
    (st,) = rep["analysis"]["statements"]
    assert st["evidence"]["waited_for_lock"] >= 0.5, st["evidence"]
    blocked_by_migration = [w for w in rep["observer"]["waits"] if "lockdrill-migration" in w["blocked_by"]]
    assert blocked_by_migration, "nothing queued behind the migration"
    assert "waited" in titles(rep["analysis"]["problems"])


def test_lock_timeout_fails_fast_instead():
    cfg = lab("2-lock-queue")
    cfg.limits.lock_timeout = 0.3
    cfg.recovery = []
    rep = rehearse(cfg)
    (m,) = rep["migrations"]
    assert m["status"] == "failed" and m["failure"]["status"] == "lock_timeout"
    assert m["failure"]["sqlstate"] == "55P03"
    assert "lock_timeout" in titles(rep["analysis"]["problems"])
    assert rep["final_version"] == {"version": 2, "dirty": True}


def test_rename_breaks_previous_app_only():
    cfg = lab("3-rename")
    cfg.recovery = ["down"]
    rep = rehearse(cfg)
    probs = titles(rep["analysis"]["problems"])
    assert "App v1 (previous) is incompatible" in probs
    assert "App v2" not in probs
    wl_errors = [p for p in rep["analysis"]["problems"] if p["id"].startswith("workload:") and "42703" in p["id"]]
    assert wl_errors, "the running v1 workload should fail with undefined_column"
    after_v2 = [c for c in rep["checks"] if c.get("app") == "v2" and c["phase"] == "after"]
    assert after_v2 and all(c["status"] == "pass" for c in after_v2)
    assert any("needs the migration first" in n["title"] for n in rep["analysis"]["notes"])


def test_staged_alternative_passes():
    rep = rehearse(lab("4-staged"))
    assert rep["analysis"]["problems"] == [], titles(rep["analysis"]["problems"])
    checks = {(c.get("app") or c["name"], c["phase"]): c["status"] for c in rep["checks"]}
    assert checks[("v1", "after")] == "pass" and checks[("v2", "after")] == "pass"
    assert checks[("full_name backfilled and in sync", "after")] == "pass"
    rec = {r["path"]: r for r in rep["recovery"]}
    assert rec["transaction"]["status"] == "partial"
    assert rec["down"]["status"] == "passed"
    assert rec["restore"]["status"] == "passed"


def test_failed_migration_and_recovery_path():
    rep = rehearse(lab("5-failure"))
    (m,) = rep["migrations"]
    assert m["status"] == "failed" and m["failure"]["sqlstate"] == "23505"
    assert rep["final_version"] == {"version": 2, "dirty": True}
    fr = rep["failure_recovery"]
    assert fr["status"] == "passed" and fr["path"].startswith("down migration")
    assert any(a["kind"] == "invalid-index" for a in rep["auto_checks"])
    rec = {r["path"]: r for r in rep["recovery"]}
    assert rec["transaction"]["status"] == "unsupported"
    assert rec["restore"]["status"] == "passed"


def test_transactional_failure_rolls_back(tmp_path):
    mig = tmp_path / "m"
    mig.mkdir()
    (mig / "000002_bad.up.sql").write_text("ALTER TABLE orders ADD COLUMN flag boolean;\nALTER TABLE orders ADD CONSTRAINT big CHECK (total_cents > 100000);\n")
    (mig / "000002_bad.down.sql").write_text("ALTER TABLE orders DROP COLUMN IF EXISTS flag;\n")
    cfg = lab("1-blocking")
    cfg.migrations.dir = mig
    cfg.recovery = ["transaction"]
    rep = rehearse(cfg)
    fr = rep["failure_recovery"]
    assert fr["status"] == "passed" and fr["path"] == "transactional rollback"
    sts = [s["status"] for s in rep["migrations"][0]["statements"]]
    assert sts == ["rolled back", "error"]


def _run_cli(args, cwd, **kw):
    return subprocess.Popen([sys.executable, "-m", "lockdrill.cli", *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, **kw)


def _slow_lab(tmp_path: Path, timeout: str = "10m") -> Path:
    (tmp_path / "m").mkdir()
    (tmp_path / "m" / "000001_sleep.up.sql").write_text("SELECT pg_sleep(120);\n")
    (tmp_path / "lockdrill.yaml").write_text(
        f"""version: 1
name: slow
postgres: {{image: {IMAGE}}}
migrations: {{dir: m}}
dataset: {{tables: {{}}}}
workload:
  clients: 2
  warmup: 500ms
  operations: [{{name: ping, sql: SELECT 1}}]
recovery: []
limits: {{total_timeout: {timeout}}}
"""
    )
    return tmp_path


def test_sigint_cancels_and_cleans_up(tmp_path):
    lab_dir = _slow_lab(tmp_path)
    p = _run_cli(["rehearse", str(lab_dir), "--out", str(tmp_path / "out")], cwd=ROOT)
    deadline = time.time() + 120
    seen = ""
    while time.time() < deadline:
        line = p.stdout.readline()
        seen += line
        if "migration under workload" in line:
            break
    time.sleep(2)
    p.send_signal(signal.SIGINT)
    out, _ = p.communicate(timeout=60)
    assert p.returncode == 130, seen + out
    rep = json.loads((tmp_path / "out" / "report.json").read_text())
    assert rep["status"] == "cancelled"
    assert rep["migrations"][0]["statements"][0]["status"] == "cancelled"
    assert no_containers_left()


def test_total_timeout_is_enforced(tmp_path):
    lab_dir = _slow_lab(tmp_path, timeout="25s")
    t = time.time()
    p = _run_cli(["rehearse", str(lab_dir), "--out", str(tmp_path / "out")], cwd=ROOT)
    p.communicate(timeout=120)
    assert p.returncode == 124
    assert time.time() - t < 60
    assert json.loads((tmp_path / "out" / "report.json").read_text())["status"] == "timed out"
    assert no_containers_left()


def test_dsn_mode_guards_and_runs():
    server = DockerServer("dsntest", IMAGE, {}, "512m", "1")
    server.start()
    try:
        with psycopg.connect(server.dsn("postgres"), autocommit=True) as c:
            c.execute("CREATE DATABASE app_prod")
        with pytest.raises(SafetyError):
            ExistingServer("x1", server.dsn("postgres")).start()
        with psycopg.connect(server.dsn("postgres"), autocommit=True) as c:
            c.execute("DROP DATABASE app_prod")
        cfg = lab("1-blocking")
        for t in cfg.dataset["tables"].values():
            t["rows"] = 2000
        cfg.recovery = ["down", "restore"]
        rep = rehearse(cfg, dsn=server.dsn("postgres"))
        assert rep["environment"]["server"]["provisioner"] == "dsn"
        assert server.password not in json.dumps(rep)
        with psycopg.connect(server.dsn("postgres"), autocommit=True) as c:
            left = [r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'lockdrill_%'")]
        assert left == []
    finally:
        server.teardown()
