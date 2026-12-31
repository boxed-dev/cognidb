# CogniDB

**Ask your database questions in plain language, safely** — a Python library for PostgreSQL, MySQL and SQLite.

```python
from cognidb import CogniDB

with CogniDB(database="sqlite:///shop.db") as db:
    result = db.query("Who are the top 5 customers by revenue?")
    print(result["results"])  # [{'name': 'Ada', 'revenue': 30.5}, ...]
    print(result["sql"])      # the exact statement that ran
```

The model never writes SQL. It describes the query as a small JSON *intent*. CogniDB checks that against your real schema, renders it with **bound parameters**, inspects the result with a SQL parser, applies your permissions, and only then runs it on a read-only connection.

## Install

```bash
pip install "cognidb[openai]"                # SQLite + OpenAI
pip install "cognidb[anthropic,postgres]"    # PostgreSQL + Anthropic
pip install "cognidb[openai,mysql]"          # MySQL + OpenAI
```

Python 3.10 or newer.

## Connect

Give the database as a URL, and put the model's key in the environment:

```bash
export OPENAI_API_KEY=...        # or: LLM_PROVIDER=anthropic and ANTHROPIC_API_KEY=...
```

```python
CogniDB(database="sqlite:///relative.db")            # four slashes for an absolute path
CogniDB(database="postgresql://user:pass@host/app")
CogniDB(database="mysql://user:pass@host/app", llm={"provider": "anthropic"})
CogniDB(config_file="cognidb.yaml")                  # see cognidb.example.yaml
```

- **TLS** certificate checks are on by default. For a local server without TLS, add `?sslmode=disable` to the URL, or set `ssl_enabled: false`.
- **Local or self-hosted models** work through any OpenAI-compatible server: `llm={"base_url": "http://localhost:11434/v1", "model_name": "..."}`.
- **Settings** come from arguments, then environment variables (`DB_TYPE`, `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DATABASE_URL`, `LLM_PROVIDER`, `LLM_API_KEY`, `LLM_MODEL`, `LLM_BASE_URL`), then the file. `DATABASE_URL` is only used when the file names no database. Unknown keys are an error.

## Results

`db.query(question, user_id=None, explain=False)` returns a dictionary and does not raise for a question it cannot answer:

| Key | Meaning |
|---|---|
| `success`, `error` | Whether it worked, and why not |
| `results`, `row_count` | Rows as dictionaries |
| `truncated` | A row limit cut the result short, so do not total it up |
| `sql` | The statement that ran; values appear as placeholders |
| `repaired` | The first attempt failed and the model corrected it |

What it can express: filters, joins, grouping, `HAVING`, sorting, paging, distinct counts, products of two columns (`quantity * price`), and totals per year, month, day or hour. It does not do subqueries, window functions or self-joins.

Teach it your vocabulary with `few_shot_examples` (see [`cognidb.example.yaml`](cognidb.example.yaml)).

## Permissions

```python
from cognidb import AccessController, CogniDB

access = AccessController()
access.create_read_only_user("ben", ["orders"])
access.create_restricted_user("ann", {
    "customers": {"columns": ["id", "name", "country"]},
    "orders": {},
})

with CogniDB(database=url, access_controller=access) as db:
    db.query("List all customers", user_id="ann")   # only id, name, country
    db.query("List all customers", user_id="ben")   # refused
    db.query("List all customers")                  # refused: no user_id
```

The model is only told about tables and columns the user may read.

> **Also use a least-privilege database role.** These checks are defense in depth; the database is the real boundary. [SECURITY.md](SECURITY.md) has copy-paste roles and row-level-security notes.

## How a question is handled

| Step | What it does |
|---|---|
| Schema | Picks the relevant tables, following foreign keys, and sends names and types. Rows are never sent to the model. |
| Intent | The model answers in JSON; unknown tables and columns are caught here and sent back once for correction. |
| Render | Identifiers are checked and quoted, values become bound parameters. |
| **SQL guard** (`cognidb.security.sql_guard`) | Parses the statement: one `SELECT`, no DDL or admin commands, no locks, no functions that read files, run SQL or change state. Anything it cannot parse is refused. |
| Permissions | Every table, column and operation the statement touches must be allowed. |
| Database | Read-only session, statement timeout, row limit. |
| Audit | One JSON line per question in `~/.cognidb/audit.log`. |

## Building blocks

`SecureQueryPipeline` is the layer under `CogniDB`. Use it to bring your own driver, or to run raw SQL from a model with `generation_mode="free_form", allow_dangerous_sql=True` (the guard still applies, but values are no longer bound). [`examples/sqlite_offline_demo.py`](examples/sqlite_offline_demo.py) shows it without any network access.

To replace only the model call, pass `CogniDB(generator=...)` an object with `generate_intent(question, schema, examples=None)`.

## Development

```bash
pip install -e ".[dev]"
pytest -q
python -m benchmarks.run --track all --fail-under 1.0
```

The benchmark is an offline security and policy regression check with canned SQL, not a score for how well a model understands questions. To include the database tests, point `COGNIDB_PG_URL` and `COGNIDB_MYSQL_URL` at throwaway databases.

[Changelog](CHANGELOG.md) · [Upgrading from 3.x](docs/migration-3.x-to-4.0.md) · [Threat model](docs/threat-model.md) · [Contributing](CONTRIBUTING.md) · MIT license
