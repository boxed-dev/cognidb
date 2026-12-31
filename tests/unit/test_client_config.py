"""Configuration rules and client behaviour that need no model."""

from __future__ import annotations

import logging
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from cognidb import CogniDB, ConfigurationError
from cognidb.ai.cost_tracker import CostTracker
from cognidb.ai.fake_generator import FakeIntentGenerator
from cognidb.ai.intent_schema import intent_from_dict
from cognidb.ai.llm_manager import LLMManager
from cognidb.config import ConfigLoader, LLMConfig, LLMProvider
from cognidb.config.loader import database_from_url

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith(("DB_", "LLM_", "OPENAI_", "ANTHROPIC_", "DATABASE_URL")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def shop(tmp_path):
    with sqlite3.connect(tmp_path / "shop.db") as db:
        db.execute("CREATE TABLE items (id INTEGER)")
        db.execute("INSERT INTO items VALUES (1), (2)")
    return "sqlite:///shop.db"


COUNT = FakeIntentGenerator(intent_from_dict({"query_type": "COUNT", "tables": ["items"]}))


def test_client_with_own_generator_needs_no_llm_settings(shop):
    with CogniDB(database=shop, generator=COUNT) as db:
        result = db.query("how many?")
        assert result["success"], result.get("error")
        assert list(result["results"][0].values()) == [2]


def test_environment_alone_is_enough(monkeypatch, shop):
    monkeypatch.setenv("DATABASE_URL", shop)
    monkeypatch.setenv("LLM_API_KEY", "k")
    settings = ConfigLoader().load()
    assert settings.database.database == "shop.db" and settings.llm.api_key == "k"


def test_database_url_does_not_displace_the_config_file(monkeypatch, tmp_path):
    (tmp_path / "c.yaml").write_text("database: {type: sqlite, database: mine.db}\n")
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@prod/other")
    settings = ConfigLoader("c.yaml").load(require_llm=False)
    assert settings.database.database == "mine.db"


def test_overrides_win_and_do_not_mix_engines(monkeypatch, shop):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@prod:6543/other")
    database = ConfigLoader().load({"database": shop}, require_llm=False).database
    assert (database.type.value, database.database, database.password) == (
        "sqlite", "shop.db", None)


@pytest.mark.parametrize("url,expected", [
    ("postgres://u:p%40ss@h/db", {"type": "postgresql", "password": "p@ss", "host": "h"}),
    ("mysql+pymysql://u@h:3307/db", {"type": "mysql", "port": 3307}),
    ("sqlite:////abs/x.db", {"type": "sqlite", "database": "/abs/x.db"}),
    ("postgresql://h/db?sslmode=disable", {"ssl_enabled": False}),
])
def test_database_urls(url, expected):
    settings = database_from_url(url)
    assert {k: settings[k] for k in expected} == expected


@pytest.mark.parametrize("overrides,message", [
    ({"security": {"enable_acess_control": True}}, "enable_acess_control"),
    ({"database": {"type": "mongodb", "database": "x"}}, "Unsupported database type"),
    ({"database": {"type": "oracle"}}, "database.type"),
    ({"cache": {"provider": "redis"}}, "not implemented"),
    ({"database": "sqlite:///shop.db"}, "LLM API key"),
])
def test_bad_settings_are_explained(overrides, message):
    with pytest.raises(ConfigurationError, match=message):
        ConfigLoader("").load(overrides)


def test_security_settings_from_a_file_are_not_dropped(tmp_path):
    (tmp_path / "c.yaml").write_text(
        "database: {type: sqlite, database: x}\n"
        "security: {repair_budget: 0, schema_top_k: 3, enable_schema_linking: false}\n")
    security = ConfigLoader("c.yaml").load(require_llm=False).security
    assert (security.repair_budget, security.schema_top_k, security.enable_schema_linking) == (
        0, 3, False)


def test_unimplemented_protection_is_announced(shop, caplog):
    with caplog.at_level(logging.WARNING, logger="cognidb"):
        CogniDB(database=shop, generator=COUNT, security={"encrypt_logs": True}).close()
    assert "security.encrypt_logs" in caplog.text


def test_example_configuration_loads(monkeypatch):
    monkeypatch.setenv("DB_PASSWORD", "x")
    monkeypatch.setenv("LLM_API_KEY", "x")
    settings = ConfigLoader(str(ROOT / "cognidb.example.yaml")).load()
    assert settings.unsupported() == []


def test_rate_limit_and_required_user(shop):
    limits = {"rate_limit_per_minute": 1}
    with CogniDB(database=shop, generator=COUNT, security=limits) as db:
        assert db.query("q", user_id="a")["success"]
        assert "Rate limit" in db.query("q", user_id="a")["error"]
        assert db.query("q", user_id="b")["success"]
    with CogniDB(database=shop, generator=COUNT,
                 security={"require_authentication": True}) as db:
        assert "user_id" in db.query("q")["error"]


def test_refresh_schema_sees_new_tables(shop, tmp_path):
    with CogniDB(database=shop, generator=COUNT) as db:
        with sqlite3.connect(tmp_path / "shop.db") as other:
            other.execute("CREATE TABLE later (id INTEGER)")
        assert "later" not in db.get_schema()
        assert "later" in db.refresh_schema()


def test_importing_does_not_configure_logging():
    code = "import logging, cognidb; print(len(logging.getLogger().handlers))"
    output = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=ROOT)
    assert output.stdout.strip() == "0"


def test_anthropic_key_is_never_handed_to_another_vendor(monkeypatch):
    """The manager used to build an OpenAI client with the configured provider's key."""
    pytest.importorskip("anthropic")
    monkeypatch.setitem(sys.modules, "openai", None)
    config = LLMConfig(provider=LLMProvider.ANTHROPIC, api_key="k")
    assert LLMManager(config, usage_path="u.json").primary_provider.name == "Anthropic"


@pytest.mark.parametrize("model,input_price", [
    ("gpt-4o-2024-08-06", 2.5), ("gpt-4o-mini", 0.15), ("claude-opus-5-6", 4.0), ("new", 10.0),
])
def test_prices_follow_the_longest_prefix(model, input_price):
    pytest.importorskip("openai")
    manager = LLMManager(LLMConfig(provider=LLMProvider.OPENAI, api_key="k"), usage_path="u.json")
    cost = manager._calculate_cost({"prompt_tokens": 1_000_000}, model)
    assert cost == pytest.approx(input_price)


def test_usage_survives_restart_and_corruption_is_reported(tmp_path, caplog):
    path = tmp_path / "usage.json"
    CostTracker(1.0, str(path)).track_usage(2.0, {"total_tokens": 5}, "m")
    assert CostTracker(1.0, str(path)).is_limit_exceeded()
    path.write_text("{broken")
    assert not CostTracker(1.0, str(path)).is_limit_exceeded()
    assert "Ignoring unreadable usage file" in caplog.text
