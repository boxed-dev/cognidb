"""The public client, end to end: real SDKs over HTTP, real databases.

Only the model's answers are canned. SQLite always runs; Postgres and MySQL run when
COGNIDB_PG_URL / COGNIDB_MYSQL_URL point at a throwaway database.
"""

from __future__ import annotations

import os
import sqlite3
from decimal import Decimal

import pytest

from cognidb import AccessController, CogniDB, ConfigurationError, create_cognidb
from cognidb.config.loader import database_from_url
from cognidb.drivers import MySQLDriver, PostgreSQLDriver, SQLiteDriver
from tests.support.llm_server import llm_server

pytest.importorskip("openai")
pytest.importorskip("anthropic")

DDL = [
    "CREATE TABLE customers (id INTEGER PRIMARY KEY, name VARCHAR(50) NOT NULL, "
    "country VARCHAR(20), ssn VARCHAR(20))",
    "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL, "
    "total NUMERIC(10,2), placed_at TIMESTAMP NULL, "
    "FOREIGN KEY (customer_id) REFERENCES customers(id))",
    "CREATE INDEX ix_orders_customer ON orders(customer_id)",
    "INSERT INTO customers VALUES (1, 'Ada', 'UK', 'SECRET-1'), (2, 'Grace', 'US', 'SECRET-2'), "
    "(3, 'Linus', 'US', 'SECRET-3')",
    "INSERT INTO orders VALUES (1, 1, 10.50, '2026-01-05 10:00:00'), "
    "(2, 1, 20.00, '2026-02-10 11:00:00'), (3, 2, 5.25, '2026-02-11 12:00:00')",
]


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith(("DB_", "LLM_", "OPENAI_", "ANTHROPIC_", "DATABASE_URL")):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))


@pytest.fixture
def llm():
    with llm_server() as server:
        yield server


@pytest.fixture(params=["sqlite", "postgresql", "mysql"])
def database(request, tmp_path):
    """Settings for a freshly seeded shop database."""
    if request.param == "sqlite":
        settings = {"type": "sqlite", "database": str(tmp_path / "shop.db")}
        driver = SQLiteDriver(settings)
    else:
        name = "COGNIDB_PG_URL" if request.param == "postgresql" else "COGNIDB_MYSQL_URL"
        if not os.environ.get(name):
            pytest.skip(f"set {name}")
        settings = {**database_from_url(os.environ[name]), "ssl_enabled": False}
        driver = (
            PostgreSQLDriver({**settings, "sslmode": "prefer"})
            if request.param == "postgresql"
            else MySQLDriver(settings)
        )
    driver.connect()

    def drop() -> None:
        for table in ("orders", "customers"):
            driver.execute_native_query(f"DROP TABLE IF EXISTS {table}")

    drop()
    for statement in DDL:
        driver.execute_native_query(statement)
    yield settings
    drop()
    driver.disconnect()


def client(database, llm, provider="openai", **kwargs) -> CogniDB:
    base = llm.url if provider == "anthropic" else llm.url + "/v1/X-compatible"
    return create_cognidb(
        database=database,
        llm={"provider": provider, "api_key": "k", "base_url": base},
        **kwargs,
    )


REVENUE = {
    "query_type": "AGGREGATE",
    "tables": ["customers", "orders"],
    "columns": ["customers.name"],
    "joins": [{"join_type": "INNER", "left_table": "customers", "right_table": "orders",
               "left_column": "id", "right_column": "customer_id"}],
    "aggregations": [{"function": "SUM", "column": "orders.total", "alias": "revenue"}],
    "group_by": ["customers.name"],
    "having": {"conditions": [{"column": "revenue", "operator": ">", "value": 1}]},
    "order_by": [{"column": "revenue", "ascending": False}],
    "limit": 5,
}


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_question_to_rows(database, llm, provider):
    llm.answer = lambda prompt: REVENUE
    with client(database, llm, provider) as db:
        result = db.query("Top customers by revenue")
        assert result["success"], result.get("error")
        assert [r["name"] for r in result["results"]] == ["Ada", "Grace"]
        assert [Decimal(str(r["revenue"])) for r in result["results"]] == [
            Decimal("30.5"), Decimal("5.25")
        ]
        assert result["truncated"] is False
        # Foreign keys reach the model, so it can work out joins.
        assert "REFERENCES customers(id)" in llm.prompts[0]


def test_monthly_totals_and_case_insensitive_search(database, llm):
    llm.answer = lambda prompt: {
        "query_type": "AGGREGATE", "tables": ["orders"],
        "columns": [{"name": "placed_at", "bucket": "month", "alias": "month"}],
        "group_by": [{"name": "placed_at", "bucket": "month"}],
        "aggregations": [{"function": "COUNT", "column": "*", "alias": "n"}],
        "order_by": [{"column": {"name": "placed_at", "bucket": "month"}}],
    }
    with client(database, llm) as db:
        assert db.query("orders per month")["results"] == [
            {"month": "2026-01", "n": 1}, {"month": "2026-02", "n": 2}
        ]
        llm.answer = lambda prompt: {
            "query_type": "SELECT", "tables": ["customers"], "columns": ["name"],
            "conditions": {"conditions": [
                {"column": "name", "operator": "ILIKE", "value": "%ADA%"}]},
        }
        assert db.query("find ada")["results"] == [{"name": "Ada"}]


def test_wrong_column_is_repaired_once_in_intent_mode(database, llm):
    good = {"query_type": "SELECT", "tables": ["customers"], "columns": ["name"], "limit": 1}
    llm.answer = lambda prompt: (
        good if "previous answer failed" in prompt else {**good, "columns": ["full_name"]}
    )
    with client(database, llm) as db:
        result = db.query("a customer")
        assert result["success"] and result["repaired"], result
        assert "Unknown column: full_name" in llm.prompts[1]
        assert len(llm.requests) == 2


def test_access_control_hides_and_protects(database, llm):
    access = AccessController()
    access.create_restricted_user("ann", {
        "customers": {"columns": ["id", "name"]}, "orders": {},
    })
    llm.answer = lambda prompt: {"query_type": "SELECT", "tables": ["customers"]}
    with client(database, llm, access_controller=access) as db:
        everything = db.query("show customers", user_id="ann")
        assert everything["success"], everything.get("error")
        assert set(everything["results"][0]) == {"id", "name"}  # * means what ann may see
        assert "ssn" not in llm.prompts[0]

        llm.answer = lambda prompt: {
            "query_type": "SELECT", "tables": ["customers"], "columns": ["ssn"]}
        denied = db.query("show ssn", user_id="ann")
        llm.answer = lambda prompt: {
            "query_type": "SELECT", "tables": ["customers"], "columns": ["zzz"]}
        missing = db.query("show zzz", user_id="ann")
        # The same answer, so nobody can find out which hidden columns exist.
        assert denied["error"] == "Unknown column: ssn"
        assert missing["error"] == "Unknown column: zzz"
        assert not db.query("anything")["success"]  # no identity
        assert not db.query("anything", user_id="stranger")["success"]


def test_database_itself_is_read_only(database, llm):
    with client(database, llm) as db, pytest.raises(Exception, match="failed"):
        db.driver.execute_native_query("DELETE FROM orders")


def test_same_named_columns_survive_a_join(database, llm):
    llm.answer = lambda prompt: {
        "query_type": "SELECT", "tables": ["orders", "customers"],
        "columns": ["orders.id", "customers.id"], "joins": REVENUE["joins"],
        "order_by": [{"column": "orders.id", "ascending": False}], "limit": 1,
    }
    with client(database, llm) as db:
        assert db.query("ids")["results"] == [{"orders_id": 3, "customers_id": 2}]


def test_native_api_contract_of_openai(tmp_path, llm, monkeypatch):
    """Against api.openai.com itself (no base_url) the newer parameter names are used."""
    sqlite3.connect(tmp_path / "a.db").execute("CREATE TABLE t (id INTEGER)")
    monkeypatch.setenv("OPENAI_BASE_URL", llm.url + "/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "from-standard-variable")
    llm.answer = lambda prompt: {"query_type": "COUNT", "tables": ["t"]}
    with CogniDB(database="sqlite:///a.db") as db:
        result = db.query("how many?")
        assert result["success"], result.get("error")
        assert llm.headers[0]["authorization"] == "Bearer from-standard-variable"
        stats = db.get_usage_stats()
        assert stats["request_count"] == 1
        assert stats["daily_cost"] == pytest.approx((1000 * 2 + 100 * 10) / 1e6)
        db.query("how many?")
        assert len(llm.requests) == 1  # answered from the cache


def test_system_tables_are_out_of_reach(database, llm):
    """This once returned password hashes to anyone whose question named the table."""
    names = ("pg_catalog.pg_authid", "pg_authid", "mysql.user", "information_schema.tables",
             "sqlite_master")
    with client(database, llm) as db:
        for name in names:
            llm.answer = lambda prompt, name=name: {"query_type": "SELECT", "tables": [name]}
            result = db.query(f"show {name}")
            assert not result["success"] and result["results"] == []


def test_provider_errors_stay_in_the_log(tmp_path, llm, caplog):
    sqlite3.connect(tmp_path / "a.db").execute("CREATE TABLE t (id INTEGER)")

    def refuse(prompt):
        raise RuntimeError("Incorrect API key provided: sk-pr***f3Qa for org-Ab12")

    llm.answer = refuse
    with client(f"sqlite:///{tmp_path}/a.db", llm, "anthropic", ) as db:
        result = db.query("how many?", explain=True)
    assert "language model request failed" in result["error"]
    assert "org-Ab12" not in str(result) and "org-Ab12" in caplog.text


def test_missing_sqlite_file_is_an_error_not_an_empty_database(tmp_path, llm):
    with pytest.raises(ConfigurationError, match="not found"):
        client(f"sqlite:///{tmp_path}/typo.db", llm)
    assert not (tmp_path / "typo.db").exists()
