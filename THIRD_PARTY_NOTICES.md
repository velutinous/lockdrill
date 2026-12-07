# Third-party notices

Lockdrill's runtime dependencies are installed by pip and are not bundled in
the wheel. Their licences, as published by each project:

| Package | Use | Licence |
|---|---|---|
| [psycopg](https://www.psycopg.org/) 3 (`psycopg[binary]`, includes libpq) | PostgreSQL connections, COPY, cancellation | LGPL-3.0-only (libpq: PostgreSQL Licence) |
| [pglast](https://github.com/lelit/pglast) | PostgreSQL parser bindings (libpg_query) | GPL-3.0-or-later (libpg_query: BSD-3-Clause) |
| [PyYAML](https://pyyaml.org/) | Lab file parsing | MIT |

Development and CI only: pytest (MIT), ruff (MIT), build (MIT), Playwright (Apache-2.0, for screenshots).

The container image additionally contains Debian packages, Python 3.13,
`postgresql-client` (PostgreSQL Licence) and `docker.io` (Apache-2.0).
Demo and test containers run the official `postgres` Docker images (PostgreSQL Licence).

**Note on pglast:** pglast is GPL-3.0-or-later. Lockdrill imports it as an
unmodified dependency installed separately by pip. If you redistribute
Lockdrill together with pglast (for example in a container image), the
combined distribution must meet the GPL's terms. Lockdrill's own source
stays under Apache-2.0.
