"""Pipeline rules that only show up with a real driver behind it."""

from __future__ import annotations

import json
import stat
from types import SimpleNamespace

import pytest

from cognidb.ai.fake_generator import FakeIntentGenerator, FakeSQLGenerator
from cognidb.ai.intent_schema import intent_from_dict
from cognidb.ai.query_generator import QueryGenerator
from cognidb.drivers import SQLiteDriver
from cognidb.pipeline import SecureQueryPipeline
from cognidb.schema.linking import link_schema
from cognidb.security import (
    AccessController,
    InputSanitizer,
    QuerySecurityValidator,
    StatementMode,
    StatementPolicy,
)

WRITE = StatementPolicy(mode=StatementMode.WRITE)


@pytest.fixture
def driver():
    drv = SQLiteDriver({"database": ":memory:", "max_result_size": 3})
    drv.connect()
    drv.execute_native_query("CREATE TABLE t (id INTEGER, secret TEXT)")
    drv.execute_native_query("INSERT INTO t VALUES (1,'a'),(2,'b'),(3,'c'),(4,'d'),(5,'e')")
    yield drv
    drv.disconnect()


def pipeline(driver, generator, **kwargs):
    kwargs.setdefault("enable_audit", False)
    return SecureQueryPipeline(
        driver=driver, generator=generator, validator=QuerySecurityValidator(),
        sanitizer=InputSanitizer(), schema=driver.fetch_schema(), **kwargs)


def raw(driver, sql, **kwargs):
    return pipeline(driver, FakeSQLGenerator(sql), generation_mode="free_form",
                    allow_dangerous_sql=True, repair_budget=0, **kwargs)


class ScriptedLLM:
    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    def generate(self, prompt, **_):
        self.prompts.append(prompt)
        return SimpleNamespace(content=self.answers.pop(0))


def test_intent_mode_never_runs_model_written_sql(driver):
    """A failed intent used to be 'repaired' with raw SQL, without allow_dangerous_sql."""
    llm = ScriptedLLM('{"query_type":"SELECT","tables":["t"],"columns":["nope"]}',
                      "SELECT 'raw sql ran'")
    result = pipeline(driver, QueryGenerator(llm, "sqlite")).run("x")
    assert not result.success and result.results == []


def test_question_the_schema_cannot_answer_is_not_retried(driver):
    llm = ScriptedLLM('{"error": "no weather data"}')
    result = pipeline(driver, QueryGenerator(llm, "sqlite")).run("will it rain?")
    assert "no weather data" in result.error and len(llm.prompts) == 1


def test_free_form_repair_sends_the_database_error(driver):
    llm = ScriptedLLM("SELECT idd FROM t", "```sql\nSELECT id FROM t WHERE id = 1\n```")
    result = pipeline(driver, QueryGenerator(llm, "sqlite"), generation_mode="free_form",
                      allow_dangerous_sql=True).run("ids")
    assert result.repaired and result.results == [{"id": 1}]
    assert "no such column: idd" in llm.prompts[1]


def test_read_only_user_cannot_write_in_write_mode(driver):
    access = AccessController()
    access.create_read_only_user("ann", ["t"])
    options = {"policy": WRITE, "access_controller": access, "enable_access_control": True}
    for sql in ("DELETE FROM t", "UPDATE t SET id = 0", "INSERT INTO t VALUES (9, 'z')"):
        result = raw(driver, sql, **options).run("x", user_id="ann")
        assert not result.success and "not allowed" in result.error
    assert driver.execute_native_query("SELECT COUNT(*) AS n FROM t") == [{"n": 5}]


def test_insert_respects_the_column_allowlist(driver):
    access = AccessController()
    access.create_restricted_user("ann", {"t": {"operations": ["select", "insert"],
                                                "columns": ["id"]}})
    options = {"policy": WRITE, "access_controller": access, "enable_access_control": True}
    assert raw(driver, "INSERT INTO t (id) VALUES (6)", **options).run("x", user_id="ann").success
    for sql in ("INSERT INTO t (id, secret) VALUES (7, 'z')", "INSERT INTO t VALUES (8, 'z')"):
        assert not raw(driver, sql, **options).run("x", user_id="ann").success


def test_row_filter_is_refused_rather_than_ignored(driver):
    access = AccessController()
    access.create_restricted_user("ann", {"t": {"row_filter": "id = 1"}})
    result = raw(driver, "SELECT id FROM t", access_controller=access,
                 enable_access_control=True).run("x", user_id="ann")
    assert not result.success and "row_filter" in result.error


def test_row_limits_are_reported(driver):
    assert raw(driver, "SELECT id FROM t").run("x").truncated is True
    assert raw(driver, "SELECT id FROM t LIMIT 2").run("x").truncated is False
    access = AccessController()
    access.create_read_only_user("ann", ["t"]).max_rows_per_query = 2
    result = raw(driver, "SELECT id FROM t", access_controller=access,
                 enable_access_control=True).run("x", user_id="ann")
    assert result.row_count == 2 and result.truncated


def test_batch_is_atomic(driver):
    policy = StatementPolicy(mode=StatementMode.WRITE, allow_multi_statement=True)
    result = raw(driver, "DELETE FROM t; INSERT INTO missing VALUES (1)", policy=policy).run("x")
    assert not result.success
    assert driver.execute_native_query("SELECT COUNT(*) AS n FROM t") == [{"n": 5}]
    assert raw(driver, "DELETE FROM t; INSERT INTO t VALUES (1, 'a')", policy=policy).run("x").success
    assert driver.execute_native_query("SELECT COUNT(*) AS n FROM t") == [{"n": 1}]


def test_complexity_limit_applies(driver):
    intent = intent_from_dict({"query_type": "SELECT", "tables": ["t"], "columns": ["id"],
        "conditions": {"conditions": [
            {"column": "id", "operator": "=", "value": i} for i in range(40)]}})
    result = pipeline(driver, FakeIntentGenerator(intent)).run("x")
    assert "too complex" in result.error


@pytest.mark.parametrize("question", ["", "   ", None, "x" * 2001])
def test_unusable_questions_fail_without_calling_the_model(driver, question):
    generator = FakeSQLGenerator("SELECT 1")
    result = pipeline(driver, generator, generation_mode="free_form", allow_dangerous_sql=True,
                      enable_audit=True).run(question)
    assert not result.success and generator.calls == 0


def test_meaning_survives_sanitizing():
    text = "price > 100 & name = 'José' <b> 東京 x<=5 a/b\x00\u202e"
    assert InputSanitizer.sanitize_natural_language(text) == (
        "price > 100 & name = 'José' <b> 東京 x<=5 a/b")


def test_audit_file_is_private(driver, tmp_path):
    path = tmp_path / "audit" / "log.jsonl"
    raw(driver, "SELECT id FROM t", enable_audit=True, audit_path=str(path)).run("ids")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text())["success"] is True


def test_log_lines_cannot_be_forged_and_omit_the_question(driver, caplog):
    with caplog.at_level("INFO", logger="cognidb"):
        raw(driver, "SELECT id FROM t", enable_audit=True).run(
            "my salary is 5", user_id="ann\nAUDIT user='root' success=True")
    lines = caplog.text.splitlines()
    assert sum("AUDIT user=" in line for line in lines) == 1
    assert "salary" not in caplog.text


def test_small_schema_is_sent_whole_and_large_one_follows_foreign_keys():
    small = {"customers": {"id": "int"}, "orders": {"total": "int"}}
    assert link_schema("customers by revenue", small) == (small, "full")
    large = {f"noise_{i}": {"z": "int"} for i in range(50)} | {
        "customers": {"id": "int"}, "orders": {"customer_id": "int REFERENCES customers(id)"}}
    linked, strategy = link_schema("top customers", large)
    assert strategy == "linked" and {"customers", "orders"} <= set(linked)


def test_tables_that_reference_each_other_take_one_place_each():
    schema = {f"noise_{i}": {"z": "int"} for i in range(9)} | {
        "teams": {"lead": "int REFERENCES people(id)"},
        "people": {"team": "int REFERENCES teams(id)", "desk": "int REFERENCES desks(id)"},
        "desks": {"id": "int"}}
    linked, _ = link_schema("list the people", schema, top_k=3)
    assert list(linked) == ["people", "teams", "desks"]
