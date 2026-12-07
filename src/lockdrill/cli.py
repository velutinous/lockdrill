"""Command-line interface."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from .errors import ConfigError, LockdrillError

EXIT_OK, EXIT_FINDINGS, EXIT_USAGE = 0, 1, 2


def _err(msg: str) -> None:
    print(f"lockdrill: {msg}", file=sys.stderr)


def _lab(arg: str | None):
    from .config import load_config

    return load_config(arg or ".")


def cmd_lint(args) -> int:
    from .adapters import get_adapter
    from .rules import lint_plans

    if args.dir:
        adapter = get_adapter(args.framework, {"multi_statement": args.multi_statement})
        plans = [adapter.plan(m) for m in adapter.discover(Path(args.dir))]
        findings = lint_plans(plans, preset_lock_timeout=args.assume_lock_timeout)
    else:
        from .rehearse import lint_lab

        findings = lint_lab(_lab(args.lab))
    if args.format == "json":
        print(json.dumps([f.to_dict() for f in findings], indent=2))
    elif args.format == "md":
        print("| Rule | Severity | Migration | Stmt | Finding |\n|---|---|---|---|---|")
        for f in findings:
            print(f"| {f.rule} | {f.severity} | {f.migration} | {f.statement} | {f.title} |")
    else:
        if not findings:
            print("No static risk indicators.")
        for f in findings:
            print(f"{f.migration}  stmt {f.statement}  {f.rule} [{f.severity}] {f.title}")
            print(f"    {f.detail}")
            if f.safer:
                print(f"    safer: {f.safer}")
    high = [f for f in findings if f.severity == "high"]
    if (args.strict and findings) or (args.fail_on_high and high):
        return EXIT_FINDINGS
    return EXIT_OK


def _install_signals(cancel):
    def handler(signum, frame):
        _err("cancelling: stopping workload, cancelling queries, removing the disposable database (Ctrl-C again to force quit)")
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        cancel.cancel("signal")

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)


def _exit_for(report: dict, fail_on: str) -> int:
    a = report["analysis"]
    if report.get("status") == "cancelled":
        return 130
    if report.get("status") == "timed out":
        return 124
    if report.get("status") == "error":
        return 3
    if fail_on == "never":
        return EXIT_OK
    if a["counts"]["problems"]:
        return EXIT_FINDINGS
    if fail_on == "static" and a["counts"]["static"]:
        return EXIT_FINDINGS
    if fail_on == "inconclusive" and (a["counts"]["inconclusive"] or a["counts"]["static"]):
        return EXIT_FINDINGS
    return EXIT_OK


def _run_once(cfg, args, quiet=False):
    from .rehearse import run_rehearsal
    from .report import build_report, write_outputs
    from .runtime import CancelToken

    cancel = CancelToken(cfg.limits.total_timeout)
    _install_signals(cancel)
    log = (lambda m: None) if quiet else (lambda m: print(m, flush=True))
    data = run_rehearsal(
        cfg,
        keep=getattr(args, "keep", False),
        allow_commands=not getattr(args, "no_commands", False),
        allow_other_databases=getattr(args, "allow_other_databases", False),
        dsn=os.environ.get(args.dsn_env) if getattr(args, "dsn_env", None) else None,
        log=log,
        cancel=cancel,
    )
    raw = (data.get("workload") or {}).get("results") or []
    report = build_report(data)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = Path(args.out) if getattr(args, "out", None) else cfg.root / "lockdrill-runs" / f"{stamp}-{data['run_id']}"
    paths = write_outputs(report, raw, out)
    return report, paths


def cmd_rehearse(args) -> int:
    cfg = _lab(args.lab)
    if args.image:
        cfg.postgres.image = args.image
    if args.dsn_env:
        if not os.environ.get(args.dsn_env):
            raise ConfigError(f"${args.dsn_env} is empty")
    report, paths = _run_once(cfg, args)
    a = report["analysis"]
    print()
    print(f"Result: {a['verdict']}  ({a['counts']['problems']} observed problems, {a['counts']['static']} static risk indicators, {a['counts']['passed']} passed, {a['counts']['inconclusive']} inconclusive)")
    for p in a["problems"][:8]:
        print(f"  ✗ {p['title']}")
    for p in a["inconclusive"][:4]:
        print(f"  ? {p['title']}")
    print(f"Report: {paths['html']}")
    print(f"        {paths['md']}  {paths['json']}")
    return _exit_for(report, args.fail_on)


def cmd_bench(args) -> int:
    cfg = _lab(args.lab)
    if args.image:
        cfg.postgres.image = args.image
    runs = []
    for i in range(args.repeat):
        print(f"run {i + 1}/{args.repeat} …", flush=True)
        args.out = str(Path(args.out_root) / f"run-{i + 1}") if args.out_root else None
        report, paths = _run_once(cfg, args, quiet=True)
        if report.get("status") != "complete":
            _err(f"run {i + 1} did not complete: {report.get('error')}")
            return 3
        a = report["analysis"]
        stmts = {f"{s['migration']}#{s['index']}": s["seconds"] for s in a["statements"] if s["seconds"] is not None}
        wl = report["workload"]["operations_during_migration"]
        runs.append(
            {
                "statements": stmts,
                "blocked_max": max((s["evidence"]["longest_wait"] for s in a["statements"]), default=0),
                "p95_during": {k: v["p95_ms"] for k, v in wl.items()},
                "problems": a["counts"]["problems"],
                "dataset": report["dataset"]["fingerprint"],
                "postgres": report["environment"]["version"].split(",")[0],
            }
        )

    def summary(values):
        vals = [v for v in values if v is not None]
        if not vals:
            return "–"
        return f"median {statistics.median(vals):.3f}  min {min(vals):.3f}  max {max(vals):.3f}"

    print()
    print(f"{args.repeat} runs · {runs[0]['postgres']} · dataset {runs[0]['dataset']} (identical across runs: {len({r['dataset'] for r in runs}) == 1})")
    print("statement seconds:")
    for k in runs[0]["statements"]:
        print(f"  {k:40} {summary([r['statements'].get(k) for r in runs])}")
    print(f"longest workload lock wait (s): {summary([r['blocked_max'] for r in runs])}")
    for op in runs[0]["p95_during"]:
        print(f"p95 during migration, {op} (ms): {summary([r['p95_during'].get(op) for r in runs])}")
    print(f"observed problems per run: {[r['problems'] for r in runs]}")
    if args.json:
        Path(args.json).write_text(json.dumps({"runs": runs, "host": {"platform": sys.platform, "cpus": os.cpu_count()}}, indent=2))
    return EXIT_OK


def cmd_view(args) -> int:
    from .report import analyze
    from .report.html import render_html
    from .report.markdown import render_markdown

    p = Path(args.report)
    if p.is_dir():
        p = p / "report.json"
    rep = json.loads(p.read_text(encoding="utf-8"))
    if "analysis" not in rep:
        raise ConfigError(f"{p} is not a Lockdrill report")
    if args.reanalyze:
        ops = p.parent / "workload.jsonl"
        if ops.exists():
            from .report import build_report

            rep["workload"] = {"results": [json.loads(line) for line in ops.read_text().splitlines() if line], "client_errors": rep["workload"].get("client_errors", [])}
            rep.pop("analysis", None)
            rep = build_report(rep)
        else:
            rep["analysis"] = analyze(rep)
    out = Path(args.out) if args.out else p.with_suffix(".html")
    out.write_text(render_html(rep), encoding="utf-8")
    if args.markdown:
        Path(args.markdown).write_text(render_markdown(rep), encoding="utf-8")
    print(out)
    return EXIT_OK


def cmd_cleanup(args) -> int:
    from .provision import cleanup_containers

    names = cleanup_containers(args.run)
    print(f"removed {len(names)} container(s)" + (": " + ", ".join(names) if names else ""))
    return EXIT_OK


def cmd_doctor(args) -> int:
    ok = True
    print(f"lockdrill {__version__}  python {sys.version.split()[0]}")
    try:
        import pglast
        import psycopg

        print(f"psycopg {psycopg.__version__} (libpq {psycopg.pq.version()})  pglast {pglast.__version__}")
    except Exception as exc:  # noqa: BLE001
        ok = False
        print(f"✗ dependency problem: {exc}")
    if shutil.which("docker"):
        cp = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"], capture_output=True, text=True, timeout=20)
        if cp.returncode == 0:
            print(f"✓ docker server {cp.stdout.strip()}")
        else:
            ok = False
            print("✗ docker is installed but the daemon is not reachable: " + cp.stderr.strip()[:200])
    else:
        print("✗ docker not found: install Docker, or use postgres.dsn_env with a disposable server")
        ok = False
    for tool in ("pg_dump", "pg_restore"):
        print(f"{'✓' if shutil.which(tool) else '·'} local {tool}: {shutil.which(tool) or 'not found (only needed with dsn_env + restore rehearsal)'}")
    return EXIT_OK if ok else 3


def cmd_init(args) -> int:
    from importlib import resources

    dest = Path(args.dir)
    if dest.exists() and any(dest.iterdir()):
        raise ConfigError(f"{dest} is not empty")
    src = resources.files("lockdrill").joinpath("templates/starter")
    _copy_tree(src, dest)
    print(f"created a starter lab in {dest}; run: lockdrill rehearse {dest}")
    return EXIT_OK


def _copy_tree(src, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for item in src.iterdir():
        if item.is_dir():
            _copy_tree(item, dest / item.name)
        else:
            (dest / item.name).write_bytes(item.read_bytes())


def cmd_import_schema(args) -> int:
    from .importer import import_schema

    text = Path(args.dump).read_text(encoding="utf-8")
    rename = None
    if args.rename:
        import yaml

        rename = yaml.safe_load(Path(args.rename).read_text(encoding="utf-8")) or {}
        if not isinstance(rename, dict):
            raise ConfigError("--rename must be a YAML mapping of old_name: new_name")
    res = import_schema(text, rename=rename, mask_literals=args.mask_literals)
    Path(args.out).write_text(res.sql, encoding="utf-8")
    print(f"wrote {args.out}: kept {res.kept} statements")
    for k, v in sorted(res.removed.items()):
        print(f"  removed {v} × {k}")
    if res.copy_rows_dropped:
        print(f"  dropped {res.copy_rows_dropped} data row(s) from COPY blocks")
    if res.renamed:
        print(f"  renamed {res.renamed} identifier occurrence(s)")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lockdrill", description="Rehearse PostgreSQL migrations in disposable environments, under concurrent load.")
    p.add_argument("--version", action="version", version=f"lockdrill {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("rehearse", help="run a full rehearsal and write a report")
    r.add_argument("lab", nargs="?", help="lab directory or lockdrill.yaml (default: .)")
    r.add_argument("--out", help="report directory (default: <lab>/lockdrill-runs/<time>-<run>)")
    r.add_argument("--image", help="override postgres.image, e.g. postgres:16")
    r.add_argument("--keep", action="store_true", help="keep the container for inspection")
    r.add_argument("--no-commands", action="store_true", help="skip app checks that run commands")
    r.add_argument("--dsn-env", help="use the disposable server whose DSN is in this environment variable instead of Docker")
    r.add_argument("--allow-other-databases", action="store_true", help="allow a DSN server that holds other databases (not recommended)")
    r.add_argument("--fail-on", choices=["observed", "static", "inconclusive", "never"], default="observed", help="what makes the exit status 1 (default: observed problems)")
    r.set_defaults(func=cmd_rehearse)

    lp = sub.add_parser("lint", help="static risk indicators only (no database)")
    lp.add_argument("lab", nargs="?")
    lp.add_argument("--dir", help="lint a migrations directory without a lab file")
    lp.add_argument("--framework", default="golang-migrate")
    lp.add_argument("--multi-statement", action="store_true")
    lp.add_argument("--assume-lock-timeout", action="store_true", help="the deploy sets lock_timeout outside the files")
    lp.add_argument("--format", choices=["text", "json", "md"], default="text")
    lp.add_argument("--strict", action="store_true", help="exit 1 on any finding")
    lp.add_argument("--fail-on-high", action="store_true", help="exit 1 on high-severity findings")
    lp.set_defaults(func=cmd_lint)

    b = sub.add_parser("bench", help="repeat a rehearsal and summarise the spread of timings")
    b.add_argument("lab", nargs="?")
    b.add_argument("--repeat", type=int, default=3)
    b.add_argument("--image")
    b.add_argument("--out-root", help="keep each run's report under this directory")
    b.add_argument("--json", help="write the summary as JSON")
    b.add_argument("--dsn-env")
    b.set_defaults(func=cmd_bench)

    v = sub.add_parser("view", help="re-render report.html (and optionally Markdown) from report.json")
    v.add_argument("report")
    v.add_argument("--out")
    v.add_argument("--markdown")
    v.add_argument("--reanalyze", action="store_true", help="recompute the analysis (uses workload.jsonl when present)")
    v.set_defaults(func=cmd_view)

    c = sub.add_parser("cleanup", help="remove Lockdrill containers left by --keep or a crash")
    c.add_argument("--run", help="only this run id")
    c.set_defaults(func=cmd_cleanup)

    d = sub.add_parser("doctor", help="check Docker, dependencies and tools")
    d.set_defaults(func=cmd_doctor)

    i = sub.add_parser("init", help="create a starter lab")
    i.add_argument("dir", nargs="?", default="lockdrill-lab")
    i.set_defaults(func=cmd_init)

    s = sub.add_parser("import-schema", help="turn a pg_dump --schema-only file into redacted DDL")
    s.add_argument("dump")
    s.add_argument("--out", required=True)
    s.add_argument("--rename", help="YAML map of identifier renames")
    s.add_argument("--mask-literals", action="store_true", help="replace every string literal")
    s.set_defaults(func=cmd_import_schema)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except LockdrillError as exc:
        _err(str(exc))
        return exc.exit_code
    except KeyboardInterrupt:
        _err("interrupted")
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
