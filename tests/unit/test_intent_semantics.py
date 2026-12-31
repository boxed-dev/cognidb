"""Intents as a model writes them, run on a real database: the answers must be right."""

from __future__ import annotations

import pytest

from cognidb.ai.intent_schema import intent_from_dict, intent_from_json
from cognidb.core.exceptions import IntentError
from cognidb.drivers import SQLiteDriver
from cognidb.intent import render_sql, resolve_intent

JOIN = {"join_type": "INNER", "left_table": "customers", "right_table": "orders",
        "left_column": "id", "right_column": "customer_id"}


@pytest.fixture
def shop():
    driver = SQLiteDriver({"database": ":memory:"})
    driver.connect()
    for sql in (
        "CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT, email TEXT)",
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER "
        "REFERENCES customers(id), total REAL, status TEXT)",
        'CREATE TABLE "Order Details" (id INTEGER, "unit price" REAL, "group" TEXT)',
        "INSERT INTO customers VALUES (1, 'Ada', NULL), (2, 'Bo', 'bo@x.io'), (3, 'Cy', NULL)",
        "INSERT INTO orders VALUES (1, 1, 10, 'paid'), (2, 1, 30, 'paid'), (3, 2, 5, 'open')",
        "INSERT INTO \"Order Details\" VALUES (1, 2.5, 'x')",
    ):
        driver.execute_native_query(sql)
    yield driver
    driver.disconnect()


def ask(driver, **intent):
    schema = driver.fetch_schema()
    resolved = resolve_intent(intent_from_dict(intent), schema)
    names = set(schema) | {c for columns in schema.values() for c in columns}
    rendered = render_sql(resolved, dialect="sqlite", known_names=names)
    return [tuple(r.values()) for r in driver.execute_native_query(rendered.sql, rendered.params)]


def where(column, operator, value=None):
    return {"conditions": [{"column": column, "operator": operator, "value": value}]}


@pytest.mark.parametrize("tables", [
    ["customers", "orders"], ["orders", "customers"], ["customers"], ["orders"],
])
def test_joined_tables_may_be_listed_in_any_way(shop, tables):
    rows = ask(shop, query_type="SELECT", tables=tables, joins=[JOIN],
               columns=["customers.name", "orders.total"],
               order_by=[{"column": "orders.id"}])
    assert rows == [("Ada", 10.0), ("Ada", 30.0), ("Bo", 5.0)]


def test_outer_join_direction_survives_reordering(shop):
    rows = ask(shop, query_type="SELECT", tables=["customers"],
               columns=["customers.name", "orders.id"],
               joins=[{"join_type": "RIGHT", "left_table": "orders", "right_table": "customers",
                       "left_column": "customer_id", "right_column": "id"}],
               conditions=where("orders.id", "IS NULL"))
    assert rows == [("Cy", None)]


def test_count_distinct_counts_distinct_values(shop):
    assert ask(shop, query_type="COUNT", tables=["orders"], columns=["customer_id"],
               distinct=True) == [(2,)]
    assert ask(shop, query_type="AGGREGATE", tables=["orders"], aggregations=[
        {"function": "COUNT", "column": "customer_id", "distinct": True}]) == [(2,)]


def test_count_per_group_keeps_the_group_label(shop):
    rows = ask(shop, query_type="COUNT", tables=["orders"], columns=["status"],
               group_by=["status"], order_by=[{"column": "status"}])
    assert rows == [("open", 1), ("paid", 2)]


def test_computed_columns_have_the_same_name_on_every_database():
    month = {"name": "placed_at", "bucket": "month"}
    intent = intent_from_dict({"query_type": "COUNT", "tables": ["orders"],
                               "columns": [month], "group_by": [month]})
    for dialect in ("sqlite", "postgres", "mysql"):
        sql = render_sql(intent, dialect=dialect).sql
        assert " AS placed_at_month, COUNT(*) AS count FROM" in sql


def test_aggregate_without_plain_columns(shop):
    total = [{"function": "SUM", "column": "total"}]
    assert ask(shop, query_type="SELECT", tables=["orders"], aggregations=total) == [(45.0,)]
    # The aggregated column listed again must not add a second, arbitrary value.
    assert ask(shop, query_type="AGGREGATE", tables=["orders"], columns=["total"],
               aggregations=total) == [(45.0,)]


@pytest.mark.parametrize("column", ["spent", "SUM(total)", "sum(orders.total)"])
def test_having_and_order_by_accept_alias_or_call(shop, column):
    rows = ask(shop, query_type="AGGREGATE", tables=["orders"], columns=["customer_id"],
               group_by=["customer_id"],
               aggregations=[{"function": "SUM", "column": "total", "alias": "spent"}],
               having=where(column, ">", 1),
               order_by=[{"column": column, "ascending": False}])
    assert rows == [(1, 40.0), (2, 5.0)]


def test_having_repeats_the_aggregate_because_postgres_rejects_aliases():
    intent = intent_from_dict({
        "query_type": "AGGREGATE", "tables": ["o"], "columns": ["s"], "group_by": ["s"],
        "aggregations": [{"function": "COUNT", "column": "*", "alias": "n"}],
        "having": where("n", ">", 5)})
    assert render_sql(intent, dialect="postgres").sql == (
        "SELECT s, COUNT(*) AS n FROM o GROUP BY s HAVING COUNT(*) > %s")


def test_two_columns_can_be_multiplied(shop):
    line = {"name": "total", "table": "orders", "times": "orders.customer_id"}
    assert ask(shop, query_type="AGGREGATE", tables=["orders"],
               aggregations=[{"function": "SUM", "column": line, "alias": "s"}]) == [(50.0,)]
    assert ask(shop, query_type="SELECT", tables=["orders"], columns=[line],
               conditions={"conditions": [{"column": line, "operator": ">", "value": 20}]},
               order_by=[{"column": line}]) == [(30.0,)]
    for bad in ({**line, "times": "nope"}, {**line, "times": "*"}, {**line, "bucket": "month"},
                {**line, "times": "id; DROP TABLE orders"}):
        with pytest.raises(IntentError):
            ask(shop, query_type="SELECT", tables=["orders"], columns=[bad])


def test_null_and_empty_list_conditions(shop):
    names = {"query_type": "SELECT", "tables": ["customers"], "columns": ["name"]}
    assert ask(shop, **names, conditions=where("email", "=", None)) == [("Ada",), ("Cy",)]
    assert ask(shop, **names, conditions=where("email", "!=", None)) == [("Bo",)]
    assert ask(shop, **names, conditions=where("id", "IN", [])) == []
    assert len(ask(shop, **names, conditions=where("id", "NOT IN", []))) == 3
    assert len(ask(shop, **names, conditions={"conditions": [{"conditions": []}]})) == 3


def test_offset_without_limit_is_not_dropped(shop):
    assert ask(shop, query_type="SELECT", tables=["orders"], columns=["id"],
               order_by=[{"column": "id"}], offset=2) == [(3,)]


def test_names_are_matched_to_the_schema_and_quoted(shop):
    assert ask(shop, query_type="SELECT", tables=["order details"],
               columns=["UNIT PRICE", "group"]) == [(2.5, "x")]
    assert ask(shop, query_type="SELECT", tables=["CUSTOMERS"], columns=["Name"],
               conditions=where("ID", "=", 1)) == [("Ada",)]


def test_reserved_and_mixed_case_names_are_quoted():
    intent = intent_from_dict({"query_type": "SELECT", "tables": ["user"],
                               "columns": ["userId", "order", "name"]})
    assert render_sql(intent, dialect="postgres").sql == (
        'SELECT "userId", "order", name FROM "user"')
    assert render_sql(intent, dialect="mysql").sql == "SELECT userId, `order`, name FROM `user`"


def test_column_alias_is_rendered():
    intent = intent_from_dict({"query_type": "SELECT", "tables": ["t"],
                               "columns": [{"name": "x", "alias": "y"}]})
    assert render_sql(intent, dialect="sqlite").sql == "SELECT x AS y FROM t"


@pytest.mark.parametrize("change,message", [
    ({"tables": ["nope"]}, "Unknown table: nope"),
    ({"columns": ["nope"]}, "Unknown column: nope"),
    ({"columns": ["orders.total"]}, "not in the query"),
    ({"columns": ["id"], "joins": [JOIN]}, "Ambiguous column id"),
    ({"limit": -1}, "limit"),
    ({"conditions": where("id", "=", {"a": 1})}, "single literal"),
    ({"conditions": where("id", ">", None)}, "needs a value"),
])
def test_unusable_intents_say_what_is_wrong(shop, change, message):
    with pytest.raises(IntentError, match=message):
        ask(shop, **{"query_type": "SELECT", "tables": ["customers"], "columns": ["name"],
                     **change})


@pytest.mark.parametrize("sql_name", ['x" OR 1=1 --', "x`y", "a;b", "a%sb", "a]b"])
def test_unsafe_names_are_refused_even_if_the_schema_has_them(sql_name):
    intent = intent_from_dict({"query_type": "SELECT", "tables": ["t"], "columns": [sql_name]})
    for dialect in ("sqlite", "postgres", "mysql"):
        with pytest.raises(IntentError):
            render_sql(intent, dialect=dialect, known_names={sql_name, "t"})


def test_json_is_found_inside_prose():
    text = 'Sure! Here it is:\n```json\n{"query_type": "COUNT", "tables": ["t"]}\n```\nAnything else?'
    assert intent_from_json(text).tables == ["t"]
