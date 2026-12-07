"""Turn raw rehearsal data into evidence: four result buckets, a timeline and caveats.

Buckets are kept strictly apart:
* static risk indicators: what the SQL is documented to do (from rules);
* observed problems: what went wrong in this rehearsal;
* successful checks: what was tested and passed;
* inconclusive: what this rehearsal could not establish, and why.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path

LOCKDRILL_MIG = "lockdrill-migration"
WORKLOAD_PREFIX = "lockdrill-workload"


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, math.ceil(p / 100 * len(s)) - 1))
    return round(s[k], 2)


def op_stats(results: list[dict]) -> dict:
    by: dict[str, list[dict]] = defaultdict(list)
    for r in results:
        by[r["op"]].append(r)
    out = {}
    for op, rs in sorted(by.items()):
        ms = [r["ms"] for r in rs if r["status"] == "ok"]
        statuses: dict[str, int] = defaultdict(int)
        for r in rs:
            statuses[r["status"]] += 1
        out[op] = {
            "kind": rs[0]["kind"],
            "count": len(rs),
            "statuses": dict(statuses),
            "p50_ms": _pct(ms, 50),
            "p95_ms": _pct(ms, 95),
            "p99_ms": _pct(ms, 99),
            "max_ms": round(max((r["ms"] for r in rs), default=0), 2),
        }
    return out


def series(results: list[dict], bucket: float = 0.1) -> list[dict]:
    """Per time bucket and op kind: completed ops, errors and worst latency."""
    b: dict[tuple, dict] = {}
    for r in results:
        k = (round(math.floor(r["t"] / bucket) * bucket, 3), r["kind"])
        e = b.setdefault(k, {"t": k[0], "kind": k[1], "n": 0, "err": 0, "max_ms": 0.0})
        e["n"] += 1
        if r["status"] not in ("ok", "cancelled"):
            e["err"] += 1
        e["max_ms"] = max(e["max_ms"], r["ms"])
    return sorted(b.values(), key=lambda e: (e["t"], e["kind"]))


def _overlap(a0, a1, b0, b1) -> float:
    if None in (a0, a1, b0, b1):
        return 0.0
    return max(0.0, min(a1, b1) - max(a0, b0))


def analyze(data: dict) -> dict:
    limits = (data.get("config") or {}).get("limits") or {}
    threshold = float(limits.get("max_lock_wait", 0.5))
    interval = (data.get("observer") or {}).get("interval", 0.05)
    results = (data.get("workload") or {}).get("results") or []
    window = data.get("migration_window") or {}
    w0, w1 = window.get("start"), window.get("end")

    rows_total = sum(t.get("rows", 0) for t in (data.get("dataset") or {}).get("tables", {}).values())
    problems: list[dict] = []
    passed: list[dict] = []
    inconclusive: list[dict] = []
    notes: list[dict] = []

    if data.get("status") not in ("complete",):
        problems.append({"id": "run", "title": f"Rehearsal did not complete ({data.get('status')})", "detail": data.get("error") or ""})

    waits = (data.get("observer") or {}).get("waits") or []
    wl_waits = [w for w in waits if str(w.get("session", "")).startswith(WORKLOAD_PREFIX)]
    mig_waits = [w for w in waits if w.get("session") == LOCKDRILL_MIG]

    # Per statement evidence.
    statements = []
    for m in data.get("migrations") or []:
        for s in m["statements"]:
            st = dict(s, migration=f"{m['version']}_{m['name']}")
            s0, s1 = s.get("start"), s.get("end")
            blocked = [w for w in wl_waits if _overlap(w["start"], w["end"], s0, s1) > 0 and LOCKDRILL_MIG in w.get("blocked_by", [])]
            ops = [r for r in results if s0 is not None and s1 is not None and s0 <= r["t"] <= s1]
            slow = [r for r in results if s0 is not None and s1 is not None and r["t"] <= s1 and r["t"] + r["ms"] / 1000 >= s0 and r["ms"] / 1000 > threshold]
            dur = (s1 - s0) if s0 is not None and s1 is not None else 0
            done_during = sum(1 for r in results if s0 is not None and s1 is not None and s0 <= r["t"] + r["ms"] / 1000 <= s1)
            before = [r for r in results if w0 is not None and r["t"] + r["ms"] / 1000 < w0]
            span_before = (w0 - min(r["t"] for r in before)) if before else 0
            st["evidence"] = {
                "ops_per_s_before": round(len(before) / span_before, 1) if span_before > 0.5 else None,
                "ops_per_s_during": round(done_during / dur, 1) if dur > 0.2 else None,
                "blocked_sessions": len({w["session"] for w in blocked}),
                "longest_wait": round(max((w["end"] - w["start"] for w in blocked), default=0.0), 3),
                "ops_started": len(ops),
                "slow_ops": len(slow),
                "slow_writes": sum(1 for r in slow if r["kind"] == "write"),
                "slow_reads": sum(1 for r in slow if r["kind"] == "read"),
                "errors": sum(1 for r in ops if r["status"] not in ("ok", "cancelled")),
                "waited_for_lock": round(sum(w["end"] - w["start"] for w in mig_waits if _overlap(w["start"], w["end"], s0, s1) > 0), 3),
                "waited_on": sorted({b for w in mig_waits if _overlap(w["start"], w["end"], s0, s1) > 0 for b in w.get("blocked_by", [])}),
            }
            statements.append(st)

    # Migration outcomes.
    for m in data.get("migrations") or []:
        label = f"{m['version']}_{m['name']}"
        if m["status"] == "ok":
            secs = (m["end"] or 0) - (m["start"] or 0)
            passed.append({"id": f"migration:{label}", "title": f"Migration {label} applied", "detail": f"{len(m['statements'])} statement(s) in {secs:.2f}s ({m['mode']})."})
        elif m["status"] in ("failed", "cancelled"):
            f = m.get("failure") or {}
            problems.append(
                {
                    "id": f"migration:{label}",
                    "title": f"Migration {label} failed" + (" (timeout)" if f.get("status") == "timeout" else " (lock_timeout)" if f.get("status") == "lock_timeout" else ""),
                    "detail": f"Statement {f.get('statement')}: {f.get('error')}" + (f" [SQLSTATE {f.get('sqlstate')}]" if f.get("sqlstate") else "")
                    + (". It ran inside a transaction, so its earlier statements were rolled back." if f.get("in_transaction") else ". It was not in a transaction, so statements before it stay applied."),
                }
            )

    # Blocking.
    for st in statements:
        ev = st["evidence"]
        if ev["slow_ops"] and (ev["blocked_sessions"] or ev["longest_wait"] > threshold):
            problems.append(
                {
                    "id": f"blocking:{st['migration']}:{st['index']}",
                    "title": f"{st['migration']} statement {st['index']} blocked the workload",
                    "detail": f"{ev['slow_writes']} write(s) and {ev['slow_reads']} read(s) took longer than {threshold:g}s while it ran; "
                    f"{ev['blocked_sessions']} client(s) waited on its lock for up to {ev['longest_wait']:.2f}s. "
                    + (f"Completed operations fell from {ev['ops_per_s_before']:.0f}/s before the migration to {ev['ops_per_s_during']:.0f}/s while it ran. " if ev.get("ops_per_s_before") and ev.get("ops_per_s_during") is not None else "")
                    + f"The statement took {st['seconds'] or 0:.2f}s on {rows_total:,} synthetic rows.",
                    "sql": st["sql"],
                }
            )
        if ev["waited_for_lock"] > threshold:
            problems.append(
                {
                    "id": f"queued:{st['migration']}:{st['index']}",
                    "title": f"{st['migration']} statement {st['index']} waited {ev['waited_for_lock']:.2f}s for its lock",
                    "detail": "It queued behind " + ", ".join(ev["waited_on"]) + ". While a strong lock request waits, later queries on the same table queue behind it (the lock queue). Use lock_timeout and retry.",
                    "sql": st["sql"],
                }
            )

    # Workload errors.
    errs: dict[tuple, int] = defaultdict(int)
    for r in results:
        if r["status"] not in ("ok", "cancelled"):
            errs[(r["op"], r["status"], r.get("sqlstate") or "", (r.get("error") or "")[:120])] += 1
    for (op, status, state, msg), n in sorted(errs.items(), key=lambda x: -x[1]):
        problems.append({"id": f"workload:{op}:{status}:{state}", "title": f"Workload operation {op!r}: {n} × {status}", "detail": f"{msg}" + (f" [SQLSTATE {state}]" if state else "")})
    if results and not errs:
        passed.append({"id": "workload", "title": "Workload ran without errors", "detail": f"{len(results):,} operations from {data['config']['workload']['clients']} clients, none failed."})
    if not results and (data.get("config") or {}).get("workload", {}).get("clients"):
        inconclusive.append({"id": "workload:none", "title": "No workload operations completed", "detail": "Blocking cannot be judged without concurrent traffic."})
    elif not results:
        inconclusive.append({"id": "workload:off", "title": "No concurrent workload configured", "detail": "Locks were recorded, but nothing measured whether they blocked traffic."})

    # Static findings cross-checked with observations.
    stmt_by_key = {(s["migration"], s["index"]): s for s in statements}
    for f in data.get("static") or []:
        mig = f["migration"].rsplit(".", 1)[0]
        st = stmt_by_key.get((mig, f["statement"]))
        obs = "not run"
        if st and st.get("status") in ("ok", "rolled back", "error", "timeout", "lock_timeout"):
            ev = st["evidence"]
            if "locking" in f.get("tags", []):
                if ev["slow_ops"] or ev["blocked_sessions"]:
                    obs = f"confirmed: {ev['blocked_sessions']} client(s) waited on it, longest {ev['longest_wait']:.2f}s"
                else:
                    obs = "not observed"
            elif "compatibility" in f.get("tags", []):
                obs = "see app checks"
            elif "failure" in f.get("tags", []):
                obs = "confirmed" if st.get("status") == "error" else "not observed"
            else:
                obs = "n/a"
            if "rewrite" in f.get("tags", []):
                obs += "; table rewritten" if st.get("rewrites") else "; no rewrite observed"
        f["observed"] = obs
        if obs.startswith("not observed") and "locking" in f.get("tags", []):
            inconclusive.append(
                {
                    "id": f"static-unconfirmed:{f['rule']}:{mig}:{f['statement']}",
                    "title": f"{f['rule']} not reproduced: {f['title']}",
                    "detail": f"The statement took {(st or {}).get('seconds') or 0:.3f}s and did not measurably block the workload here. The lock it takes is documented PostgreSQL behaviour; on a larger table or busier server it lasts longer.",
                }
            )

    # Checks.
    checks = data.get("checks") or []
    by_app: dict[str, dict] = defaultdict(lambda: {"before": [], "after": []})
    for c in checks:
        if c["kind"] == "app":
            by_app[c["app"]][c["phase"]].append(c)
    roles = {c["app"]: c.get("role") for c in checks if c["kind"] == "app"}
    for app, phases in by_app.items():
        role = roles.get(app)
        bf = [c for c in phases["before"] if c["status"] in ("fail", "error")]
        af = [c for c in phases["after"] if c["status"] in ("fail", "error")]
        skipped = [c for c in phases["before"] + phases["after"] if c["status"] == "skipped"]
        if skipped:
            inconclusive.append({"id": f"app:{app}:skipped", "title": f"App {app}: command checks skipped", "detail": skipped[0].get("detail", "")})
        if af:
            what = "the previous application version (still running during a deploy)" if role == "previous" else "the next application version"
            problems.append(
                {
                    "id": f"app:{app}:after",
                    "title": f"App {app} ({role}) is incompatible with the migrated schema",
                    "detail": f"{len(af)} of {len(phases['after'])} check(s) fail after the migration, so {what} breaks: "
                    + "; ".join(f"{c['name']}: {c.get('detail', '')}" for c in af[:3]),
                }
            )
        elif phases["after"]:
            passed.append({"id": f"app:{app}:after", "title": f"App {app} ({role}) works against the migrated schema", "detail": f"{len(phases['after'])} check(s) passed after the migration."})
        if bf and role == "previous":
            inconclusive.append({"id": f"app:{app}:before", "title": f"App {app} already fails before the migration", "detail": "Its checks or the baseline schema are wrong, so its after-migration result says little: " + "; ".join(f"{c['name']}: {c.get('detail', '')}" for c in bf[:3])})
        elif bf and role == "next" and not af:
            notes.append({"id": f"app:{app}:order", "title": f"App {app} needs the migration first", "detail": "It fails before the migration and passes after, so deploy the migration before this version."})
        elif not bf and role == "next" and phases["before"] and not af:
            passed.append({"id": f"app:{app}:before", "title": f"App {app} also works before the migration", "detail": "Deploy order between this version and the migration does not matter."})

    for c in checks:
        if c["kind"] != "invariant":
            continue
        item = {"id": f"invariant:{c['name']}:{c['phase']}", "title": f"Invariant {c['name']} ({c['phase']} migration)", "detail": c.get("detail", "")}
        (passed if c["status"] == "pass" else problems).append(item)

    for a in data.get("auto_checks") or []:
        if a["kind"] == "invalid-index":
            problems.append({"id": f"auto:{a['object']}", "title": f"INVALID index left behind: {a['object']}", "detail": "A failed CREATE INDEX CONCURRENTLY leaves an invalid index that still slows writes. Drop it and retry."})
        else:
            notes.append({"id": f"auto:{a['object']}", "title": f"Constraint {a['object']} is NOT VALID", "detail": "Existing rows are not checked yet; run VALIDATE CONSTRAINT in a later step."})

    fr = data.get("failure_recovery")
    if fr:
        item = {"id": "failure-recovery", "title": f"Failure recovery ({fr.get('path')}): {fr['status']}", "detail": fr.get("summary", "")}
        {"passed": passed, "failed": problems}.get(fr["status"], inconclusive).append(item)

    for r in data.get("recovery") or []:
        item = {"id": f"recovery:{r['path']}", "title": f"Recovery path '{r['path']}': {r['status']}", "detail": r.get("detail") or "; ".join(f"{s.get('migration', s.get('step'))}: {s.get('status')}" for s in r.get("steps", []))}
        if r["status"] == "passed":
            passed.append(item)
        elif r["status"] == "failed":
            problems.append(item)
        else:
            inconclusive.append(item)
        for s in r.get("steps") or []:
            if s.get("status") == "unsupported":
                inconclusive.append({"id": f"recovery:{r['path']}:{s.get('migration')}", "title": f"{r['path']} recovery unsupported for {s.get('migration')}", "detail": s.get("detail", "")})

    obs = data.get("observer") or {}
    if obs.get("errors"):
        inconclusive.append({"id": "observer", "title": "Lock observer had errors", "detail": "; ".join(obs["errors"][:3])})
    if obs.get("max_sample_ms", 0) > interval * 1000 * 2:
        notes.append({"id": "observer:slow", "title": "Lock sampling fell behind", "detail": f"One sample took {obs['max_sample_ms']:.0f} ms; waits shorter than that may be missed."})

    verdict = "problems observed" if problems else ("inconclusive" if inconclusive and not passed else "no problems observed")
    return {
        "verdict": verdict,
        "counts": {"static": len(data.get("static") or []), "problems": len(problems), "passed": len(passed), "inconclusive": len(inconclusive)},
        "problems": problems,
        "passed": passed,
        "inconclusive": inconclusive,
        "notes": notes,
        "statements": statements,
        "op_stats": op_stats(results),
        "op_stats_during": op_stats([r for r in results if w0 is not None and w1 is not None and w0 <= r["t"] <= w1]),
        "series": series(results),
        "rows_total": rows_total,
        "interpretation": interpretation(data, rows_total),
    }


def interpretation(data: dict, rows_total: int) -> list[str]:
    env = data.get("environment") or {}
    wl = (data.get("config") or {}).get("workload") or {}
    srv = env.get("server") or {}
    out = [
        f"This was a rehearsal on {rows_total:,} synthetic rows ({_bytes((data.get('dataset') or {}).get('database_bytes'))}). Statement durations grow with table size, I/O speed and cache state, so they are not a forecast of production downtime.",
        f"The workload was {wl.get('clients', 0)} client(s) with {wl.get('think_time', 0) * 1000:.0f} ms think time. Production traffic, connection pools and retry behaviour differ; a lock that blocked {wl.get('clients', 0)} clients here blocks every client that touches the table in production.",
        "Lock-queue stalls depend on long transactions that are running when the migration starts. This rehearsal only has the long transactions the workload defines (operations with 'hold').",
        f"Server: {(env.get('version') or 'unknown').split(',')[0]} via {srv.get('provisioner', '?')}" + (f" (CPU limit {srv.get('cpu_limit')}, memory limit {srv.get('memory_limit')})" if srv.get("provisioner") == "docker" else "") + ". Settings such as shared_buffers, maintenance_work_mem and max_parallel_maintenance_workers change index build and rewrite times; the values used are listed under Environment.",
        "There is no replication here: WAL volume, standby replay lag and replica query conflicts caused by the migration are not measured.",
        f"Lock waits are sampled every {int(((data.get('observer') or {}).get('interval') or 0.05) * 1000)} ms, so waits shorter than that can be missed and durations are accurate to about one interval.",
    ]
    return out


def _bytes(n) -> str:
    if not n:
        return "size unknown"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def build_report(data: dict) -> dict:
    """The report document written to report.json (raw per-op results are written separately)."""
    analysis = analyze(data)
    rep = {k: v for k, v in data.items() if k != "workload"}
    rep["workload"] = {
        "client_errors": (data.get("workload") or {}).get("client_errors", []),
        "operations": analysis.pop("op_stats"),
        "operations_during_migration": analysis.pop("op_stats_during"),
        "series": analysis.pop("series"),
        "slow": sorted(
            [r for r in (data.get("workload") or {}).get("results", []) if r["status"] != "ok" or r["ms"] > 100],
            key=lambda r: -r["ms"],
        )[:400],
        "total": len((data.get("workload") or {}).get("results", [])),
    }
    rep["analysis"] = analysis
    return rep


def write_outputs(report: dict, raw_results: list[dict], out_dir: Path) -> dict[str, Path]:
    from .html import render_html
    from .markdown import render_markdown

    out_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "json": out_dir / "report.json",
        "html": out_dir / "report.html",
        "md": out_dir / "report.md",
        "ops": out_dir / "workload.jsonl",
    }
    paths["json"].write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    paths["html"].write_text(render_html(report), encoding="utf-8")
    paths["md"].write_text(render_markdown(report), encoding="utf-8")
    with paths["ops"].open("w", encoding="utf-8") as fh:
        for r in raw_results:
            fh.write(json.dumps(r, default=str) + "\n")
    return paths
