# Contributing

Thanks for helping. Bug reports with a lab file that reproduces the problem
are the most useful contribution.

## Development setup

```bash
git clone https://github.com/velutinous/lockdrill && cd lockdrill
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
ruff check src tests examples
pytest -m "not integration"          # fast, no Docker
pytest -m integration                # needs Docker; LOCKDRILL_TEST_IMAGE=postgres:15 to change the version
```

## Ground rules

- **Evidence over claims.** A rule may say what PostgreSQL documents. Only
  the rehearsal may say what happened. Keep the four result buckets separate.
- **Every rule needs** a lock mode, a plain-English effect, a safer
  alternative, a link to the PostgreSQL docs and a unit test in
  `tests/test_rules.py`.
- **Behaviour changes need tests.** Anything that touches the database needs
  an integration test.
- **No real data, ever.** Fixtures use the synthetic generators and example
  domains.
- **Keep the dependency list short.** Ask in an issue before adding a dependency.

## Adding a migration framework

Implement the adapter protocol in `src/lockdrill/adapters/__init__.py`. See
[docs/ADAPTERS.md](docs/ADAPTERS.md). Mirror the framework's real
transaction and bookkeeping behaviour, and cite its source in the module
docstring.

## Pull requests

Describe what changed and how you tested it, and update `CHANGELOG.md`
under "Unreleased".
