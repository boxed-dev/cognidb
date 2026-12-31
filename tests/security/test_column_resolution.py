"""Column permissions must hold for every way SQL can name a column.

``ann`` may read all of ``orders`` but only ``id`` and ``name`` of ``users``.
"""

from __future__ import annotations

import random
import sqlite3

import pytest

from cognidb.core.exceptions import SecurityError
from cognidb.security import AccessController
from cognidb.security.sql_guard import GuardError, analyze, split_statements

SCHEMA = {
    "users": {"id": "INTEGER", "name": "TEXT", "ssn": "TEXT"},
    "orders": {"id": "INTEGER", "user_id": "INTEGER", "total": "INTEGER"},
}
READ = frozenset({"SELECT"})


def _access() -> AccessController:
    access = AccessController()
    access.create_restricted_user("ann", {"users": {"columns": ["id", "name"]}, "orders": {}})
    return access


def _authorize(sql: str, dialect: str, *, schema=None) -> None:
    """The pipeline's checks, without a database."""
    result = analyze(sql, dialect=dialect, allowed_operations=READ, schema=schema)
    if result.unverified_functions:
        raise GuardError(f"unverified: {result.unverified_functions}")
    access = _access()
    access.check_table_access("ann", [t.key for t in result.tables])
    for table in result.tables:
        columns = result.columns_by_table.get(table.key, ())
        access.check_column_access("ann", table.key, list(columns))


@pytest.mark.parametrize("sql,dialect", [
    # one alias used for two tables
    ("SELECT a.ssn FROM users a WHERE EXISTS (SELECT 1 FROM orders a)", "sqlite"),
    ("SELECT a.ssn FROM (users AS a CROSS JOIN orders AS a)", "sqlite"),
    ("SELECT (SELECT a.ssn FROM orders a) FROM users a", "sqlite"),
    # an alias over a group of joined tables
    ("SELECT x.ssn FROM (users CROSS JOIN orders) AS x", "postgres"),
    # an alias that renames columns by position
    ("SELECT name FROM users AS u(x, y, name)", "postgres"),
    # the whole row
    ("SELECT u FROM users u", "postgres"),
    ("SELECT (u).ssn FROM users u", "postgres"),
    ("SELECT ssn(users) FROM users", "postgres"),
    ("SELECT row_to_json(u) FROM users u", "postgres"),
    # columns read without being selected
    ("SELECT orders.id FROM orders NATURAL JOIN users", "postgres"),
    ("SELECT orders.id FROM orders JOIN users USING (ssn)", "postgres"),
    ("SELECT id FROM users WHERE ssn LIKE '1%'", "mysql"),
    ("SELECT count(*) AS ssn FROM users GROUP BY ssn", "postgres"),
    ("SELECT id AS ssn FROM users ORDER BY ssn || ''", "postgres"),
    ("SELECT id FROM users UNION SELECT id FROM users ORDER BY ssn", "sqlite"),
    # a CTE named like the table it reads
    ("WITH users AS (SELECT * FROM users) SELECT ssn FROM users", "postgres"),
    # other tables, however they are spelled
    ('SELECT id FROM "Users"', "postgres"),
    ('SELECT id FROM "public.users"', "postgres"),
    ("SELECT id FROM evil.users", "postgres"),
    # SQL inside a string, and functions that could read anything
    ("SELECT query_to_xml('SELECT ssn FROM users', true, true, '')", "postgres"),
    ("SELECT pg_catalog.query_to_xml('SELECT 1', true, true, '')", "postgres"),
    ("SELECT my_function()", "postgres"),
    ("SELECT * FROM my_function() AS t", "postgres"),
    # comments that end earlier, or start later, than a careless parser thinks
    ("SELECT id FROM orders /* /* */ UNION SELECT ssn FROM users -- */", "sqlite"),
    ("SELECT id FROM orders /* /* */ UNION SELECT ssn FROM users -- */", "mysql"),
    ("SELECT id FROM orders WHERE 1=1--1 UNION SELECT ssn FROM users", "mysql"),
    # comments that MySQL executes
    ("SELECT id FROM orders /*!50000 UNION SELECT ssn FROM users */", "mysql"),
    ("SELECT id FROM orders /*! UNION SELECT ssn FROM users */", "mysql"),
])
def test_hidden_column_is_refused(sql, dialect):
    with pytest.raises(SecurityError):
        _authorize(sql, dialect)
    with pytest.raises(SecurityError):
        _authorize(sql, dialect, schema=SCHEMA)


@pytest.mark.parametrize("sql,dialect", [
    ("SELECT COUNT(*) FROM users", "postgres"),
    ("SELECT id AS x FROM users ORDER BY x", "postgres"),
    ("SELECT u.name, SUM(o.total) AS t FROM users u JOIN orders o ON o.user_id = u.id "
     "GROUP BY u.name HAVING SUM(o.total) > 5 ORDER BY t DESC LIMIT 5", "postgres"),
    ("SELECT name, total FROM users JOIN orders ON orders.user_id = users.id", "sqlite"),
    ("SELECT x FROM (SELECT total AS x FROM orders) s JOIN users ON users.id = s.x", "postgres"),
    ("WITH r AS (SELECT user_id, SUM(total) t FROM orders GROUP BY user_id) "
     "SELECT name, t FROM r JOIN users ON users.id = r.user_id", "mysql"),
    ("SELECT DATE_TRUNC('month', NOW()), TO_CHAR(NOW(), 'YYYY') FROM orders", "postgres"),
    ("SELECT name, ROW_NUMBER() OVER (ORDER BY id) FROM users", "sqlite"),
    ("SELECT id FROM users UNION SELECT total FROM orders ORDER BY id", "sqlite"),
])
def test_ordinary_analytics_is_not_refused(sql, dialect):
    _authorize(sql, dialect, schema=SCHEMA)


@pytest.mark.parametrize("sql,dialect", [
    ("SELECT id FROM orders FOR UPDATE", "postgres"),
    ("SELECT setval('s', 1)", "postgres"),
    ("SELECT nextval('s')", "postgres"),
    ("SELECT set_config('statement_timeout', '0', false)", "postgres"),
    ("SELECT pg_sleep_for('5 seconds')", "postgres"),
    ("SELECT pg_advisory_lock(1)", "postgres"),
    ("SELECT GET_LOCK('a', 10)", "mysql"),
    ("SELECT /*+ MAX_EXECUTION_TIME(0) */ id FROM orders", "mysql"),
])
def test_read_mode_refuses_side_effects(sql, dialect):
    with pytest.raises(GuardError):
        analyze(sql, dialect=dialect, allowed_operations=READ)


@pytest.mark.parametrize("sql,dialect", [
    ("SELECT rolpassword FROM pg_authid", "postgres"),
    ("SELECT passwd FROM pg_catalog.pg_shadow", "postgres"),
    ("SELECT id FROM orders WHERE EXISTS (SELECT 1 FROM pg_stat_activity)", "postgres"),
    ("WITH s AS (SELECT * FROM pg_settings) SELECT * FROM s", "postgres"),
    ("SELECT table_name FROM information_schema.tables", "postgres"),
    ("SELECT current_setting('data_directory')", "postgres"),
    ("SELECT pg_get_viewdef('v')", "postgres"),
    ("SELECT authentication_string FROM mysql.user", "mysql"),
    ("SELECT * FROM INFORMATION_SCHEMA.PROCESSLIST", "mysql"),
    ("SELECT @@secure_file_priv", "mysql"),
    ("SELECT sql FROM sqlite_master", "sqlite"),
    ("SELECT sql FROM main.SQLITE_SCHEMA", "sqlite"),
    ("SELECT * FROM pragma_table_info('users')", "sqlite"),
    ("SELECT rolpassword FROM pg_authid", None),
])
def test_system_tables_are_refused(sql, dialect):
    with pytest.raises(GuardError):
        analyze(sql, dialect=dialect, allowed_operations=READ, schema=SCHEMA)


def test_an_application_table_may_look_like_a_system_table():
    schema = {"pg_notes": {"id": "int"}}
    assert analyze("SELECT id FROM pg_notes", dialect="postgres", allowed_operations=READ,
                   schema=schema).tables
    with pytest.raises(GuardError):
        analyze("SELECT id FROM pg_catalog.pg_notes", dialect="postgres",
                allowed_operations=READ, schema=schema)


def test_batches_keep_every_statements_columns():
    result = analyze(
        "SELECT ssn FROM users; SELECT id FROM users", dialect="sqlite",
        allowed_operations=READ, allow_multi_statement=True,
    )
    assert result.columns_by_table["users"] == ("id", "ssn")


def test_split_statements_ignores_semicolons_in_literals():
    assert split_statements("INSERT INTO t VALUES ('a;b'); DELETE FROM t;", "sqlite") == [
        "INSERT INTO t VALUES ('a;b')", "DELETE FROM t",
    ]


class _RandomQueries:
    """Small random SELECTs that lean on aliases, nesting and shadowed names."""

    ALIASES = ("a", "b", "users", "orders", "id", "name")
    COLUMNS = ("id", "name", "ssn", "total", "user_id", "*")

    def __init__(self, seed: int):
        self.rng = random.Random(seed)  # noqa: S311 - reproducible test data

    def _column(self, scope: list[str]) -> str:
        name = self.rng.choice(self.COLUMNS)
        if name == "*" or self.rng.random() < 0.6:
            return f"{self.rng.choice(scope)}.{name}"
        return name

    def _predicate(self, scope: list[str], depth: int) -> str:
        if depth and self.rng.random() < 0.4:
            source, inner = self._from(scope, depth - 1)
            return f"EXISTS (SELECT 1 {source} WHERE {self._predicate(scope + inner, 0)})"
        column = self._column(scope).replace("*", "ssn")
        return f"CAST({column} AS TEXT) > '5'"

    def _item(self, scope: list[str], depth: int) -> tuple[str, list[str]]:
        alias, roll = self.rng.choice(self.ALIASES), self.rng.random()
        if depth and roll < 0.25:
            return f"({self.select(depth - 1, scope)}) AS {alias}", [alias]
        if depth and roll < 0.4:
            left, a = self._item(scope, depth - 1)
            right, b = self._item(scope, depth - 1)
            return f"({left} CROSS JOIN {right})", a + b
        return f"{self.rng.choice(('users', 'orders'))} AS {alias}", [alias]

    def _from(self, scope: list[str], depth: int) -> tuple[str, list[str]]:
        text, names = self._item(scope, depth)
        while self.rng.random() < 0.4:
            other, more = self._item(scope, depth)
            join = self.rng.choice((", {}", " NATURAL JOIN {}", " JOIN {} USING (id)",
                                    " JOIN {} USING (ssn)", " LEFT JOIN {} ON 1 = 1"))
            text, names = text + join.format(other), names + more
        return f"FROM {text}", names

    def select(self, depth: int, scope: list[str] | None = None) -> str:
        source, names = self._from(scope or [], depth)
        visible = (scope or []) + names
        columns = ", ".join(self._column(visible) for _ in range(self.rng.randint(1, 2)))
        sql = f"SELECT {columns} {source}"
        if self.rng.random() < 0.4:
            sql += f" WHERE {self._predicate(visible, depth)}"
        return sql


def _database(ssn_prefix: str) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE users (id INTEGER, name TEXT, ssn TEXT)")
    db.execute("CREATE TABLE orders (id INTEGER, user_id INTEGER, total INTEGER)")
    for i in range(1, 4):
        db.execute("INSERT INTO users VALUES (?, ?, ?)", (i, f"n{i}", f"{ssn_prefix}{i * 7 % 5}"))
        db.execute("INSERT INTO orders VALUES (?, ?, ?)", (i, 4 - i, i * 10))
    return db


def test_accepted_queries_never_depend_on_hidden_data():
    """Two databases differ only in ``ssn``, so an accepted query must not tell them apart."""
    first, second = _database("1"), _database("9")

    def rows(db: sqlite3.Connection, sql: str) -> object:
        try:
            return sorted(map(repr, db.execute(sql).fetchmany(50)))
        except sqlite3.Error:
            return "error"

    queries = _RandomQueries(seed=7)
    executed = 0
    for _ in range(4000):
        sql = queries.select(queries.rng.randint(0, 2))
        try:
            _authorize(sql, "sqlite", schema=SCHEMA if queries.rng.random() < 0.5 else None)
        except SecurityError:
            continue
        result = rows(first, sql)
        assert result == rows(second, sql), f"leaks ssn: {sql}"
        executed += result != "error"
    assert executed > 200, "the generator no longer produces enough valid queries"
