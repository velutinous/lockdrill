# Security model

Lockdrill runs SQL that you wrote, against databases it creates, with data it
generates. These are the assets it protects, what it trusts, and the controls.

## Assets

1. **Production data and systems.** Lockdrill must never touch them.
2. **Secrets on the machine**: database passwords, tokens in environment variables.
3. **The host running Lockdrill.**

## Trust boundaries

| Input | Trusted? | Handling |
|---|---|---|
| Lab file and migration SQL | Trusted as your own code, but validated | Unknown keys are rejected. Server settings, image names and the tracking-table name are checked against strict patterns. App commands must be argv lists (no shell). |
| Imported schema dumps (`import-schema`) | **Untrusted** | Parsed with the PostgreSQL parser. Only structural DDL is kept. Data, owners, grants, comments, roles, user mappings, subscriptions and psql meta-commands are dropped, and the result must still parse. |
| Example and third-party lab directories | **Untrusted until read** | App `command` checks execute code. Read them first, or use `--no-commands`. SQL checks always run inside a transaction that is rolled back. |
| Database output (errors, catalog text) | Untrusted text | Redacted, and HTML-escaped in the viewer. The report JSON is embedded with `<` and `>` escaped so it cannot close its script tag. |

## Controls

**No production access by construction**
- The default provisioner starts a new container bound to `127.0.0.1` on a
  random port, with a random 24-byte password that only lives in memory and
  in the container's environment.
- DSN mode (`--dsn-env` / `postgres.dsn_env`) refuses a server that is a
  standby or that holds any database other than `postgres`, `template0`,
  `template1` and `lockdrill*`, unless `--allow-other-databases` is passed.
  It only creates and drops databases named `lockdrill_<run>_*`.
- There is no feature that copies rows from a real database. Data is
  always synthetic, and email generators only accept RFC 2606 example domains.

**Secrets kept out of artifacts**
- Every string in the report passes through the redactor. It removes the
  generated password, passwords in DSNs, `password=` / `token:` style pairs,
  values of environment variables whose names look secret (PASSWORD, SECRET,
  TOKEN, API_KEY, PRIVATE), plus your own `redaction.patterns`.
- `redaction.sql_literals: true` replaces string literals in the SQL shown in reports.
- Integration tests assert that the generated password does not appear in
  the report.
- The container receives its password through the process environment
  (`docker run -e POSTGRES_PASSWORD`), not on the command line, so it does
  not show in `ps`.

**Bounded, cancellable execution**
- There is a global deadline, per-statement timeouts for every connection,
  and Ctrl-C / SIGTERM cancel queries with `pg_cancel_backend()`.
- Cleanup always runs. Containers carry the label `io.lockdrill`, and
  `lockdrill cleanup` removes any left behind (for example after `kill -9`).
- Containers run with CPU and memory limits (`postgres.cpus`, `postgres.memory`).

**Report viewer**
- The HTML file is self-contained with a CSP of `default-src 'none'`: no
  fonts, scripts or images are loaded from the network, so opening a report
  leaks nothing.

## Not covered

- Lockdrill does not sandbox your migration SQL. It runs inside the
  disposable server with superuser rights there (in Docker mode). A
  migration can still do anything PostgreSQL allows a superuser to do inside
  that container, for example `COPY ... TO PROGRAM`. Don't rehearse
  migrations you would not run yourself.
- App `command` checks run on your machine with your user's rights.
- Docker mode needs access to the Docker daemon, which is effectively root
  on most systems. That is a property of Docker, not of Lockdrill.
