"""High-level client: configuration in, answers out.

    from cognidb import CogniDB

    with CogniDB(database="sqlite:///shop.db", llm={"provider": "openai"}) as db:
        print(db.query("Top 5 customers by revenue")["results"])
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__ as __version__
from .ai import LLMManager, QueryGenerator
from .ai.llm_manager import InMemoryCache
from .config import ConfigLoader, DatabaseType
from .core.exceptions import CogniDBError, ConfigurationError, RateLimitError
from .pipeline import SecureQueryPipeline
from .pipeline.secure_query import QueryResult
from .security import AccessController, InputSanitizer, QuerySecurityValidator
from .security.statement_policy import StatementMode, StatementPolicy

logger = logging.getLogger(__name__)


class CogniDB:
    """
    Ask a database questions in plain language.

    Every question goes through one secure pipeline: the model describes the query as
    a structured intent, CogniDB checks it against the schema, renders it with bound
    parameters, and applies the SQL guard and access rules before running it.

    One instance can be shared between threads; database calls run one at a time.
    """

    def __init__(self,
                 config_file: str | None = None,
                 *,
                 generator: Any | None = None,
                 access_controller: AccessController | None = None,
                 **overrides: Any):
        """
        Connect to the database and prepare the pipeline.

        Args:
            config_file: Path to a YAML/JSON file. By default the standard locations
                and environment variables are used.
            generator: Your own intent generator (an object with ``generate_intent``)
                to use instead of a configured LLM provider.
            access_controller: Per-user permissions. Passing one turns access control
                on, and every query then needs a ``user_id``.
            **overrides: Settings by section, which win over the file and environment,
                e.g. ``database="postgresql://..."``, ``llm={"provider": "anthropic"}``
                or ``security={"max_query_complexity": 50}``.

        Raises:
            ConfigurationError: If the settings are incomplete or invalid.
            ConnectionError: If the database cannot be reached.
        """
        self.config_loader = ConfigLoader(config_file)
        self.settings = self.config_loader.load(overrides, require_llm=generator is None)
        logging.getLogger("cognidb").setLevel(self.settings.log_level.upper())
        for name in self.settings.unsupported():
            logger.warning("Setting %s is on, but CogniDB does not implement it", name)

        if access_controller is not None:
            self.settings.security.enable_access_control = True
        self.access_controller = access_controller or AccessController()
        self.input_sanitizer = InputSanitizer()
        self.security_validator = QuerySecurityValidator(
            max_query_complexity=self.settings.security.max_query_complexity,
            allow_subqueries=self.settings.security.allow_subqueries,
        )
        self.llm_manager: LLMManager | None = None
        self.query_generator = generator or self._create_generator()
        self._limiter = _RateLimiter(
            per_minute=self.settings.security.rate_limit_per_minute,
            per_hour=self.settings.security.rate_limit_per_hour,
        )

        self.policy = self._create_policy()
        self.driver = self._create_driver()
        self.driver.connect()
        try:
            self.schema = self.driver.fetch_schema()
            if not self.schema:
                logger.warning("No tables are visible to this database user")
            self.pipeline = self._create_pipeline()
        except Exception:
            self.driver.disconnect()
            raise
        logger.info("CogniDB initialized successfully")

    def query(self,
              natural_language_query: str,
              user_id: str | None = None,
              explain: bool = False) -> dict[str, Any]:
        """
        Answer a natural-language question.

        Args:
            natural_language_query: The question
            user_id: Who is asking; required when access control is on
            explain: Also ask the model to explain the query (one more model call)

        Returns:
            A dictionary with ``success``, ``results`` (a list of dicts), ``row_count``,
            ``truncated``, ``sql`` and, on failure, ``error``. It does not raise for a
            question that cannot be answered.
        """
        try:
            self._admit(user_id)
        except CogniDBError as e:
            return QueryResult(
                success=False, query=natural_language_query, error=str(e)
            ).to_dict()

        self._use_current_schema()
        return self.pipeline.run(
            natural_language_query,
            user_id=user_id,
            explain=explain,
        ).to_dict()

    def optimize_query(self, sql_query: str) -> dict[str, Any]:
        """
        Ask the model for a faster version of a SQL query. Nothing is executed.

        Args:
            sql_query: SQL query to optimize

        Returns:
            Dictionary with optimized query and explanation
        """
        try:
            optimized_sql, explanation = self.query_generator.optimize_query(
                sql_query, self.schema, indexes=self.driver.indexes
            )
        except Exception as e:
            logger.error("Query optimization failed: %s", e)
            return {'success': False, 'error': str(e)}
        return {
            'success': True,
            'original_query': sql_query,
            'optimized_query': optimized_sql,
            'explanation': explanation
        }

    def suggest_queries(self, partial_query: str, user_id: str | None = None) -> list[str]:
        """
        Get query suggestions based on partial input.

        Args:
            partial_query: Partial natural language query
            user_id: Who is asking; required when access control is on

        Returns:
            List of suggested queries
        """
        try:
            return self.query_generator.suggest_queries(
                self.input_sanitizer.sanitize_natural_language(partial_query),
                self.pipeline.visible_schema(user_id),
            )
        except Exception as e:
            logger.error("Failed to generate suggestions: %s", e)
            return []

    def get_schema(self, table_name: str | None = None) -> dict[str, Any]:
        """
        Get database schema information, regardless of any user's permissions.

        Args:
            table_name: Optional specific table name

        Returns:
            ``{table: {column: type}}``
        """
        if table_name:
            return {table_name: copy.deepcopy(self.schema.get(table_name, {}))}
        return copy.deepcopy(self.schema)

    def refresh_schema(self) -> dict[str, Any]:
        """Re-read the schema now, e.g. after a migration, and return it."""
        self.driver.invalidate_schema_cache()
        self.schema = self.pipeline.schema = self.driver.fetch_schema()
        return self.get_schema()

    def get_usage_stats(self) -> dict[str, Any]:
        """Get usage statistics including costs (empty with a custom generator)."""
        return self.llm_manager.get_usage_stats() if self.llm_manager else {}

    def close(self) -> None:
        """Close the database connection."""
        self.driver.disconnect()

    def __enter__(self) -> CogniDB:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    # Private methods

    def _admit(self, user_id: str | None) -> None:
        security = self.settings.security
        if security.require_authentication and not user_id:
            raise CogniDBError("A user_id is required (security.require_authentication)")
        if security.enable_rate_limiting:
            self._limiter.take(user_id or "")

    def _use_current_schema(self) -> None:
        """Pick up schema changes once the driver's cached copy expires."""
        try:
            self.schema = self.pipeline.schema = self.driver.fetch_schema()
        except CogniDBError as e:
            logger.warning("Keeping the previous schema: %s", e)

    def _create_policy(self) -> StatementPolicy:
        security = self.settings.security
        if security.allow_only_select:
            return StatementPolicy()
        logger.warning(
            "allow_only_select is off, but questions only ever produce SELECT statements; "
            "writes need SecureQueryPipeline with your own generator"
        )
        return StatementPolicy(
            mode=StatementMode.WRITE,
            allow_multi_statement=security.allow_multi_statement,
        )

    def _create_driver(self) -> Any:
        """Create the driver, importing only the connector it needs."""
        import cognidb.drivers as drivers

        db = self.settings.database
        config: dict[str, Any] = {
            'host': db.host,
            'port': db.port,
            'database': db.database,
            'username': db.username,
            'password': db.password,
            'query_timeout': db.query_timeout,
            'max_result_size': db.max_result_size,
            'schema_ttl': self.settings.cache.schema_ttl,
            # The database enforces read mode too, whatever the checks above it miss.
            'read_only': self.policy.mode is StatementMode.READ,
        }
        if db.type is DatabaseType.SQLITE:
            path = Path(db.database).expanduser()
            if db.database != ":memory:" and not path.exists():
                # sqlite3 would create an empty file, turning a typo into "no such table".
                raise ConfigurationError(f"SQLite database not found: {path}")
            config['database'] = db.database if db.database == ":memory:" else str(path)
            return drivers.SQLiteDriver({**config, **db.options})

        verify = self.settings.security.require_ssl if db.ssl_enabled is None else db.ssl_enabled
        config.update(
            ssl_enabled=verify,
            ssl_ca_cert=db.ssl_ca_cert,
            ssl_client_cert=db.ssl_client_cert,
            ssl_client_key=db.ssl_client_key,
        )
        try:
            if db.type is DatabaseType.MYSQL:
                return drivers.MySQLDriver({**config, **db.options})
            # Without verification, still encrypt when the server can.
            config['sslmode'] = 'verify-full' if verify else 'prefer'
            return drivers.PostgreSQLDriver({**config, **db.options})
        except ImportError as e:
            raise ConfigurationError(str(e)) from e

    def _create_generator(self) -> QueryGenerator:
        cache = self.settings.cache
        url = urlsplit(self.settings.llm.base_url or "")
        if url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"):
            logger.warning(
                "llm.base_url uses http: the API key and questions are sent unencrypted"
            )
        self.llm_manager = LLMManager(
            self.settings.llm,
            cache_provider=InMemoryCache() if cache.llm_response_ttl > 0 else None,
            cache_ttl=cache.llm_response_ttl,
            usage_path=str(Path(self.settings.data_dir).expanduser() / "usage.json"),
        )
        return QueryGenerator(
            self.llm_manager,
            database_type=self.settings.database.type.value
        )

    def _create_pipeline(self) -> SecureQueryPipeline:
        security = self.settings.security
        return SecureQueryPipeline(
            driver=self.driver,
            generator=self.query_generator,
            validator=self.security_validator,
            sanitizer=self.input_sanitizer,
            schema=self.schema,
            access_controller=self.access_controller,
            enable_access_control=security.enable_access_control,
            few_shot_examples=self.settings.llm.few_shot_examples,
            audit_path=security.audit_log_path,
            enable_audit=security.enable_audit_logging,
            policy=self.policy,
            enable_schema_linking=security.enable_schema_linking,
            schema_top_k=security.schema_top_k,
            max_schema_tables=security.max_schema_tables,
            repair_budget=security.repair_budget,
            # Free-form raw SQL is not exposed through the high-level client.
            generation_mode="intent",
        )


class _RateLimiter:
    """Sliding-window limit on questions per caller."""

    def __init__(self, *, per_minute: int, per_hour: int):
        self._limits = ((60, per_minute), (3600, per_hour))
        self._calls: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def take(self, caller: str) -> None:
        with self._lock:
            now = time.monotonic()
            for name in [n for n, c in self._calls.items() if c[-1] <= now - 3600]:
                del self._calls[name]
            calls = self._calls.get(caller, deque())
            while calls and calls[0] <= now - 3600:
                calls.popleft()
            for seconds, limit in self._limits:
                recent = [t for t in calls if t > now - seconds]
                if len(recent) >= limit:
                    wait = max(1, int(seconds - (now - recent[0]))) if recent else seconds
                    raise RateLimitError(
                        f"Rate limit exceeded; try again in {wait} seconds", retry_after=wait
                    )
            calls.append(now)
            self._calls[caller] = calls


def create_cognidb(**kwargs: Any) -> CogniDB:
    """
    Create a CogniDB instance with configuration.

    Args:
        **kwargs: The same arguments as :class:`CogniDB`

    Returns:
        CogniDB instance
    """
    return CogniDB(**kwargs)
