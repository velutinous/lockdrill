"""Disposable PostgreSQL servers.

``DockerServer`` starts a fresh, labelled container bound to 127.0.0.1 on a random
port with a random password, and removes it (with its anonymous volumes) on
teardown. ``ExistingServer`` uses a server you already made disposable (for
example a CI service container) and refuses anything that looks shared.

Both expose ``dsn(dbname)`` and run Lockdrill's work in databases named
``lockdrill_<run>_*`` that they create and drop themselves.
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import time

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from .errors import ProvisionError, SafetyError

LABEL = "io.lockdrill"


def _docker(args: list[str], timeout: float = 120, check: bool = True) -> subprocess.CompletedProcess:
    if shutil.which("docker") is None:
        raise ProvisionError("docker is not installed or not on PATH (or set postgres.dsn_env to use an existing disposable server)")
    try:
        cp = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise ProvisionError(f"docker {args[0]} timed out after {timeout:.0f}s") from exc
    if check and cp.returncode != 0:
        raise ProvisionError(f"docker {args[0]} failed: {cp.stderr.strip()[:500]}")
    return cp


class Server:
    kind = "abstract"
    run_id: str
    secrets: list[str]

    def dsn(self, dbname: str) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    def exec_tool(self, argv: list[str], timeout: float) -> subprocess.CompletedProcess:  # pragma: no cover
        raise NotImplementedError

    def describe(self) -> dict:  # pragma: no cover
        raise NotImplementedError

    def teardown(self) -> None:  # pragma: no cover
        raise NotImplementedError

    def db_name(self, suffix: str) -> str:
        return f"lockdrill_{self.run_id}_{suffix}"


class DockerServer(Server):
    kind = "docker"

    def __init__(self, run_id: str, image: str, settings: dict[str, str], memory: str | None, cpus: str | None, startup_timeout: float = 60):
        self.run_id = run_id
        self.image = image
        self.settings = settings
        self.memory = memory
        self.cpus = cpus
        self.startup_timeout = startup_timeout
        self.password = secrets.token_urlsafe(24)
        self.secrets = [self.password]
        self.container = f"lockdrill-{run_id}"
        self.port: int | None = None
        self.started = False

    def start(self) -> None:
        args = [
            "run", "-d",
            "--name", self.container,
            "--label", f"{LABEL}=1",
            "--label", f"{LABEL}.run={self.run_id}",
            "-e", "POSTGRES_PASSWORD",
            "-e", "POSTGRES_USER=lockdrill",
            "-e", "POSTGRES_DB=postgres",
            "-p", "127.0.0.1::5432",
            "--shm-size", "256m",
        ]
        if self.memory:
            args += ["--memory", self.memory]
        if self.cpus:
            args += ["--cpus", self.cpus]
        args.append(self.image)
        for k, v in self.settings.items():
            args += ["-c", f"{k}={v}"]
        env = dict(os.environ, POSTGRES_PASSWORD=self.password)
        if shutil.which("docker") is None:
            raise ProvisionError("docker is not installed or not on PATH (or set postgres.dsn_env to use an existing disposable server)")
        try:
            cp = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=600, env=env)
        except subprocess.TimeoutExpired as exc:
            raise ProvisionError("docker run timed out (image pull too slow?)") from exc
        if cp.returncode != 0:
            raise ProvisionError(f"could not start {self.image}: {cp.stderr.strip()[:500]}")
        self.started = True
        out = _docker(["port", self.container, "5432/tcp"]).stdout.strip().splitlines()
        m = re.search(r":(\d+)$", out[0] if out else "")
        if not m:
            raise ProvisionError(f"could not read the mapped port: {out!r}")
        self.port = int(m.group(1))
        self._wait_ready()

    def _wait_ready(self) -> None:
        deadline = time.monotonic() + self.startup_timeout
        last = ""
        while time.monotonic() < deadline:
            try:
                with psycopg.connect(self.dsn("postgres"), connect_timeout=2) as c:
                    c.execute("SELECT 1")
                    return
            except psycopg.Error as exc:
                last = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
            state = _docker(["inspect", "-f", "{{.State.Running}}", self.container], check=False).stdout.strip()
            if state == "false":
                logs = _docker(["logs", "--tail", "20", self.container], check=False).stderr[-800:]
                raise ProvisionError(f"PostgreSQL container exited during startup:\n{logs}")
            time.sleep(0.3)
        raise ProvisionError(f"PostgreSQL was not ready after {self.startup_timeout:.0f}s ({last})")

    def dsn(self, dbname: str) -> str:
        return make_conninfo(host="127.0.0.1", port=self.port, user="lockdrill", password=self.password, dbname=dbname)

    def exec_tool(self, argv: list[str], timeout: float) -> subprocess.CompletedProcess:
        env = dict(os.environ, PGPASSWORD=self.password)
        return subprocess.run(
            ["docker", "exec", "-e", "PGPASSWORD", self.container, *argv],
            capture_output=True,
            timeout=timeout,
            env=env,
        )

    def tool_conn_args(self, dbname: str) -> list[str]:
        return ["-h", "127.0.0.1", "-p", "5432", "-U", "lockdrill", "-d", dbname]

    def describe(self) -> dict:
        return {"provisioner": "docker", "image": self.image, "container": self.container, "memory_limit": self.memory, "cpu_limit": self.cpus}

    def teardown(self) -> None:
        if self.started:
            _docker(["rm", "-f", "-v", self.container], check=False, timeout=60)
            self.started = False


SYSTEM_DBS = {"postgres", "template0", "template1"}


class ExistingServer(Server):
    """A server the user declares disposable. Lockdrill refuses servers that hold other databases."""

    kind = "dsn"

    def __init__(self, run_id: str, dsn: str, allow_other_databases: bool = False):
        self.run_id = run_id
        self.base_dsn = dsn
        params = conninfo_to_dict(dsn)
        self.secrets = [v for k, v in params.items() if k == "password" and v]
        self.allow_other = allow_other_databases
        self.params = params

    def start(self) -> None:
        try:
            with psycopg.connect(self.base_dsn, connect_timeout=5, autocommit=True) as c:
                names = [r[0] for r in c.execute("SELECT datname FROM pg_database")]
                can_create = c.execute("SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()
                in_recovery = c.execute("SELECT pg_is_in_recovery()").fetchone()[0]
        except psycopg.Error as exc:
            raise ProvisionError(f"could not connect to the DSN server: {str(exc).strip()[:300]}") from exc
        if in_recovery:
            raise SafetyError("the DSN points at a standby (pg_is_in_recovery() = true); Lockdrill only runs on a disposable primary")
        others = [n for n in names if n not in SYSTEM_DBS and not n.startswith("lockdrill")]
        if others and not self.allow_other:
            raise SafetyError(
                "the DSN server holds other databases ("
                + ", ".join(sorted(others)[:5])
                + ("…" if len(others) > 5 else "")
                + "). Lockdrill only rehearses on disposable servers. Use a fresh server, or pass --allow-other-databases if you are sure it is a throwaway."
            )
        if not can_create or not can_create[0]:
            raise ProvisionError("the DSN role needs CREATEDB to make rehearsal databases")

    def dsn(self, dbname: str) -> str:
        return make_conninfo(self.base_dsn, dbname=dbname)

    def exec_tool(self, argv: list[str], timeout: float) -> subprocess.CompletedProcess:
        tool = argv[0]
        if shutil.which(tool) is None:
            raise ProvisionError(f"{tool} is not installed locally")
        env = dict(os.environ)
        if self.params.get("password"):
            env["PGPASSWORD"] = self.params["password"]
        return subprocess.run(argv, capture_output=True, timeout=timeout, env=env)

    def tool_conn_args(self, dbname: str) -> list[str]:
        p = self.params
        out = ["-d", dbname]
        if p.get("host"):
            out += ["-h", p["host"]]
        if p.get("port"):
            out += ["-p", str(p["port"])]
        if p.get("user"):
            out += ["-U", p["user"]]
        return out

    def describe(self) -> dict:
        p = self.params
        return {"provisioner": "dsn", "host": p.get("host", "local socket"), "port": p.get("port", "5432")}

    def teardown(self) -> None:
        try:
            with psycopg.connect(self.base_dsn, connect_timeout=5, autocommit=True) as c:
                for (name,) in c.execute("SELECT datname FROM pg_database WHERE datname LIKE %s", (f"lockdrill_{self.run_id}_%",)).fetchall():
                    c.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
        except psycopg.Error:
            pass


def cleanup_containers(run_id: str | None = None) -> list[str]:
    """Remove Lockdrill containers (all, or one run's). Returns removed names."""
    flt = f"label={LABEL}.run={run_id}" if run_id else f"label={LABEL}=1"
    cp = _docker(["ps", "-a", "--filter", flt, "--format", "{{.Names}}"], check=False)
    names = [n for n in cp.stdout.split() if n]
    if names:
        _docker(["rm", "-f", "-v", *names], check=False)
    return names
