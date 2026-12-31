# Contributing to CogniDB

Thanks for helping improve secure NL→SQL tooling.

Please follow the [Code of Conduct](CODE_OF_CONDUCT.md).

## Setup

```bash
git clone https://github.com/boxed-dev/cognidb
cd cognidb
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

To include the database tests, point `COGNIDB_PG_URL` and `COGNIDB_MYSQL_URL` at throwaway
databases, e.g. `postgresql://postgres:postgres@localhost:5432/cognidb`.

## Guidelines

1. Prefer small, focused PRs.
2. Add tests for security-sensitive changes under `tests/security/`.
3. Do not weaken SELECT-only defaults without discussion.
4. Keep dependencies lean — heavy ML stacks belong in optional extras.

## Good first contributions

- More security regression tests
- Docs/examples for PostgreSQL and MySQL
- CI improvements

## Releasing

Maintainers: bump `__version__` in `cognidb/__init__.py` (the only place), update `CHANGELOG.md`, and publish a GitHub Release tagged `vX.Y.Z`. The publish workflow builds it and uploads to PyPI.
