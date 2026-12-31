# Changelog

## 4.1.0

Security fixes, and the first release in which the `CogniDB` client works out of the box.
Upgrading is strongly recommended if you use access control or `allow_dangerous_sql`.

### Security
- **Column permissions could be bypassed** in raw SQL (`free_form` mode or `sql_override`).
  The guard kept one list of aliases for the whole statement, so a column read through a
  reused alias was checked against the wrong table. Columns are now resolved per query
  scope. Also closed: aliases that rename columns, aliases over a group of joins, whole-row
  references, `NATURAL`/`USING` joins, functions that run SQL from a string, and SQL hidden
  in comments that MySQL executes.
- **Intent mode could run raw model-written SQL.** When a query failed, the repair attempt
  fell back to free-form SQL without `allow_dangerous_sql`. Repairs now stay in intent mode.
- **System tables are out of reach.** A question that named `pg_catalog.pg_authid` or
  `mysql.user` could return password hashes if the database role was allowed to read them.
  The guard now refuses system schemas, server variables and introspection functions, and
  intents can only use tables from the schema CogniDB read.
- Answers no longer repeat the model provider's error text (it can quote key fragments and
  account names), and a hidden column gives the same error as one that does not exist.
- Application logs no longer contain questions, and user input cannot forge log lines.
- **Per-table operations are enforced.** In write mode, a "read-only" user could delete.
- **`row_filter` is refused instead of ignored.** It never filtered anything.
- `max_rows_per_query` and `max_query_complexity` are enforced (default complexity is now 30).
- Read mode also makes the database session read-only, and refuses row locks and functions
  that change state. With access control on, functions CogniDB does not know are refused.
- The configured provider's API key, schema and question are no longer sent to OpenAI as a
  fallback when another provider fails.
- `validate_table_name("users;--")` no longer returns `True`.
- The audit log is created readable by its owner only.

### Fixed: client and configuration
- `CogniDB(database={...})`, `create_cognidb(...)` and environment-only configuration failed.
- With default settings every query was denied, because access control was on with no users.
- Any PostgreSQL or MySQL index made every question fail.
- `repair_budget`, schema-linking options, `allow_multi_statement` and the TLS file settings
  were dropped when read from a file. MySQL defaulted to port 5432.
- A misspelled SQLite path created an empty database. It is now an error.
- Importing the package reconfigured the application's logging.

### Fixed: answers
- Questions lost characters such as `>`, `&`, accents and all non-Latin scripts.
- Joins failed when the model listed both tables, which it usually does.
- "Count distinct" returned the plain count.
- `= NULL`, empty `IN` lists, `OFFSET` without `LIMIT`, column aliases, reserved words,
  mixed-case PostgreSQL names, and `HAVING` or `GROUP_CONCAT` on PostgreSQL.
- Same-named columns from two tables overwrote each other in the result.
- The model is told today's date, foreign keys, and only the tables the user may read.

### Fixed: databases
- MySQL: every query with a value was rejected; login to a default MySQL 8 server failed;
  `ssl_ca_cert` raised an error; later reads kept returning old data; a truncated result
  broke the next query.
- PostgreSQL: connections stayed "idle in transaction" and were dropped after 60 seconds;
  a dropped connection failed the next query; keys were invisible to read-only roles.
- `transaction()` did not roll back, and sharing a driver between threads mixed up results.

### Fixed: models
- Anthropic: requests were rejected (`system` and `temperature`).
- OpenAI: current models reject `max_tokens` and `temperature`; they are no longer sent.
- Anthropic and local models needed the `openai` package.
- Responses are cached, cost limits use current prices, and corrupt usage files are reported.
- Vault secrets came back wrapped, and numeric AWS secrets became numbers.

### Added
- Database URLs, `DATABASE_URL`, `LLM_BASE_URL`, `CogniDB(generator=...)`,
  `CogniDB(access_controller=...)`, `refresh_schema()`, and `truncated` in results.
- Intents: `ILIKE`, distinct aggregates, products of two columns (`quantity * price`), and totals per year, month, day or hour.

### Changed
- Unknown configuration keys are an error, and `enable_access_control` defaults to off as
  documented. Passing an `access_controller` turns it on.
- A count from an intent is returned as `count` on every database (it was `COUNT(*)` or
  `count`, depending on the engine).
- Default models are `gpt-6-sol` and `claude-opus-5-6`; `temperature` is unset.
- Options that never did anything (`encrypt_logs`, `encrypt_cache`, `allowed_ip_ranges`, ...)
  now log a warning when switched on. Cache providers other than `in_memory` are refused.
- Each driver uses one connection; `pool_size` has no effect.
- Requires `sqlglot>=26,<31`, `openai>=1.56`, `anthropic>=0.42`.

## 4.0.0 — security foundations (breaking)

A ground-up hardening of the security core. The regex/`sqlparse` checks are
replaced by a real SQL AST guard, values are always bound parameters, and the
secure path is the default.

### Breaking changes
- **`generation_mode="intent"` is now the DEFAULT.** Raw free-form LLM SQL is
  opt-in behind `allow_dangerous_sql=True` (it cannot be parameterized).
- **The intent renderer returns `RenderedSQL(sql, params)`** and requires a
  `dialect` (`render_sql(intent, dialect=...)`); `SecureQueryPipeline` takes a
  `dialect` (auto-inferred from the driver) and threads bound parameters through
  execution. No value is ever interpolated into SQL.
- Access control **fails closed**: when `enable_access_control=True` but the
  user identity or controller is missing, the query is denied (never skipped).
- `cognidb/security/query_parser.py` (the `sqlparse` tokenizer path) is removed.

### Security
- **AST guard (`cognidb.security.sql_guard`, sqlglot)** is the single source of
  parsing truth. Structural gating catches what regex could not: data-modifying
  CTEs (`WITH … (DELETE …) SELECT`), `UNION ALL`, stacked statements, and
  DDL/admin (`PRAGMA`/`ATTACH`/`COPY`/`VACUUM`/`GRANT`) — none can be hidden by
  comments, casing, or quoting.
- **Correct table extraction** for comma-joins, schema-qualified, and
  bracket-quoted identifiers (the old regex missed these → allowlist bypass /
  fail-open). ACL now checks the exact tables the DB executes.
- **Dangerous-function denylist** on the AST (`load_file`, `pg_read_file`,
  `readfile`, `load_extension`, `pg_sleep`, `sleep`, `benchmark`, `dblink`, …).
- **Parameter binding everywhere**; the tautology/UNION textual denylists are
  removed as false guarantees (defended by params + read-only role + allowlist).
- **Drivers**: bound parameters, streaming cursors with row caps (no more
  `fetchall`-then-slice DoS), Postgres `sslmode=verify-full`, MySQL
  `ssl_verify_identity` + `MAX_EXECUTION_TIME`, SQLite interrupt watchdog,
  generic (non-leaking) error messages.
- **Secrets**: per-install random KDF salt (≥600k iterations), `repr`-safe
  secret fields, `${ENV_VAR}` expansion on config load.
- **Adversarial red-team fixes**: quote-stripped function matching (so
  `"pg_read_file"(…)` cannot dodge the denylist), scope-resolved table
  extraction (a CTE whose name collides with a real table no longer empties the
  ACL), multi-table `SELECT *`/unqualified-column attribution (fail closed),
  `SELECT … INTO` rejected, schema-qualified ACL keys (`evil.users` ≠ `users`),
  and `run(sql_override=…)` gated behind `allow_dangerous_sql`.
- Removed the unused `InputSanitizer` value/limit/offset helpers (dead surface);
  the sanitizer now covers only the NL question and identifier introspection.

### Tooling
- CI gates: ruff, mypy, bandit, pip-audit, and a coverage floor; test matrix
  3.10–3.13. `requires-python >= 3.10`. Adversarial corpus expanded and
  re-framed around the AST guard.

## 3.0.1

Intent mode, column allowlists, adversarial corpus, SQLite E2E, Postgres CI,
threat model, and release packaging on top of the 3.0.0 library core.
Install from Git until `cognidb==3.0.1` is available on PyPI.

### Security / product law
- **Read mode** default (SELECT); **write mode** opt-in for INSERT/UPDATE/DELETE only
- **DDL always rejected**; multi-statement only with write mode + second opt-in
- **Table and column allowlists** enforced when access control is enabled (fail-closed on `SELECT *` with column restrictions)
- **Schema linking** with bounded full-schema fallback
- **One repair attempt** on execution failure (re-validated against policy)
- **Adversarial SQL corpus** under `tests/security/corpus/` for closed-fail regressions
- Threat model documented in `docs/threat-model.md` + `SECURITY.md`

### Architecture
- `SecureQueryPipeline` is the only NL→SQL→execute path
- **Intent mode** (`generation_mode="intent"`): `QueryIntent` → `cognidb.intent.render_sql`
- `StatementPolicy`, table/column extractors, schema linker
- `FakeSQLGenerator` / `FakeIntentGenerator` for offline tests and demos
- Dialects: **SQLite, PostgreSQL, MySQL**
- Public API version **3.0.1** (`pyproject.toml`, `cognidb.__version__`, `cognidb.client`)

### Tests / examples
- Unit + security + SQLite E2E coverage; Postgres integration when `DATABASE_URL` is set
- Offline demo: `examples/sqlite_offline_demo.py`

### Docs / community
- CONTEXT.md glossary, ADRs 0001–0010, ROADMAP, threat model
- CONTRIBUTING, CODE_OF_CONDUCT, GitHub issue/PR templates

## 3.0.0 — secure library core

Major SoTA-oriented library release tagged as `v3.0.0`:
read-mode default, `SecureQueryPipeline`, statement policy, schema linking,
dialects (SQLite / PostgreSQL / MySQL), and public API 3.0.0.

## 2.0.1
- Initial revive: installable API, MIT, CI, SQLite driver, basic pipeline
