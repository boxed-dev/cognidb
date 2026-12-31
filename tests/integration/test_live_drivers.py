"""Connection behaviour that only a real server shows (Postgres and MySQL)."""

from __future__ import annotations

import os
import threading

import pytest

from cognidb.config.loader import database_from_url
from cognidb.core.exceptions import ExecutionError
from cognidb.drivers import MySQLDriver, PostgreSQLDriver

DRIVERS = {
    "postgres": ("COGNIDB_PG_URL", PostgreSQLDriver, {"sslmode": "prefer"}),
    "mysql": ("COGNIDB_MYSQL_URL", MySQLDriver, {}),
}
pytestmark = pytest.mark.integration


@pytest.fixture(params=DRIVERS)
def connect(request):
    variable, driver_class, extra = DRIVERS[request.param]
    if not os.environ.get(variable):
        pytest.skip(f"set {variable}")
    opened = []

    def _connect(**overrides):
        driver = driver_class(
            {**database_from_url(os.environ[variable]), "max_result_size": 5, **extra, **overrides}
        )
        driver.connect()
        opened.append(driver)
        return driver

    setup = _connect()
    for table in ("live_child", "live_parent"):
        setup.execute_native_query(f"DROP TABLE IF EXISTS {table}")
    setup.execute_native_query(
        "CREATE TABLE live_parent (id INTEGER PRIMARY KEY, code VARCHAR(9) UNIQUE)")
    setup.execute_native_query(
        "CREATE TABLE live_child (id INTEGER PRIMARY KEY, parent_id INTEGER, "
        "FOREIGN KEY (parent_id) REFERENCES live_parent(id))")
    setup.execute_native_query("CREATE INDEX live_ix ON live_child(parent_id)")
    setup.execute_native_query(
        "INSERT INTO live_parent VALUES " + ", ".join(f"({i}, 'c{i}')" for i in range(1, 10)))
    yield _connect
    for table in ("live_child", "live_parent"):
        setup.execute_native_query(f"DROP TABLE {table}")
    for driver in opened:
        driver.disconnect()


def _count(driver) -> int:
    return driver.execute_native_query("SELECT COUNT(*) AS n FROM live_child")[0]["n"]


def test_reads_do_not_pin_a_snapshot_or_hold_a_transaction(connect):
    reader, writer = connect(), connect()
    assert _count(reader) == 0
    writer.execute_native_query("INSERT INTO live_child VALUES (1, 1)")
    assert _count(reader) == 1
    if isinstance(reader, PostgreSQLDriver):
        state = writer.execute_native_query(
            "SELECT state FROM pg_stat_activity WHERE pid = %s",
            (reader.connection.get_backend_pid(),))
        assert state == [{"state": "idle"}]  # not "idle in transaction"


def test_truncated_result_leaves_the_connection_usable(connect):
    driver = connect()
    for sql in ("SELECT id FROM live_parent", "SELECT id FROM live_parent LIMIT 8"):
        rows = driver.execute_native_query(sql)
        assert len(rows) == 5 and rows.truncated
        assert driver.execute_native_query("SELECT 1 AS ok") == [{"ok": 1}]


def test_failed_transaction_changes_nothing(connect):
    driver = connect()
    with pytest.raises(ExecutionError), driver.transaction():
        driver.execute_native_query("INSERT INTO live_child VALUES (1, 1)")
        driver.execute_native_query("INSERT INTO live_child VALUES (1, 1)")
    assert _count(connect()) == 0
    with driver.transaction():
        driver.execute_native_query("INSERT INTO live_child VALUES (1, 1)")
    assert _count(connect()) == 1


def test_same_named_columns_are_all_returned(connect):
    rows = connect().execute_native_query(
        "SELECT a.id, b.id FROM live_parent a JOIN live_parent b ON b.id = a.id + 1 "
        "ORDER BY a.id LIMIT 1")
    assert rows == [{"id": 1, "id_2": 2}]


def test_recovers_when_the_server_drops_the_connection(connect):
    driver, admin = connect(), connect()
    if isinstance(driver, PostgreSQLDriver):
        admin.execute_native_query(
            "SELECT pg_terminate_backend(%s)", (driver.connection.get_backend_pid(),))
    else:
        admin.execute_native_query(f"KILL {driver.connection.connection_id}")
    assert driver.execute_native_query("SELECT 7 AS v") == [{"v": 7}]


def test_shared_between_threads(connect):
    driver, wrong = connect(), []

    def work(base: int) -> None:
        for value in range(base, base + 20):
            try:
                if driver.execute_native_query("SELECT %s AS v", (value,)) != [{"v": value}]:
                    wrong.append(value)
            except Exception as e:  # noqa: BLE001 - any failure is the finding
                wrong.append(e)

    threads = [threading.Thread(target=work, args=(i * 100,)) for i in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert wrong == []


def test_schema_describes_keys_and_keeps_indexes_apart(connect):
    driver = connect()
    schema = driver.fetch_schema()
    assert "PRIMARY KEY" in schema["live_child"]["id"]
    assert "REFERENCES live_parent(id)" in schema["live_child"]["parent_id"]
    # Index lists used to appear as extra "tables" and crash prompt building.
    assert all(isinstance(columns, dict) for columns in schema.values())
    assert any("live_ix" in name for name in driver.indexes["live_child"])


def test_read_only_connection_refuses_writes(connect):
    with pytest.raises(ExecutionError):
        connect(read_only=True).execute_native_query("INSERT INTO live_child VALUES (1, 1)")
