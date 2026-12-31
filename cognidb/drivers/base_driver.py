"""Base implementation for database drivers with common functionality."""

from __future__ import annotations

import logging
import threading
import time
from abc import abstractmethod
from collections.abc import Iterable, Sequence
from contextlib import contextmanager
from typing import Any

from ..core.exceptions import ConnectionError, ExecutionError, SchemaError
from ..core.interfaces import DatabaseDriver

logger = logging.getLogger(__name__)


class QueryRows(list[dict[str, Any]]):
    """Result rows, plus whether the row cap cut them short."""

    truncated: bool = False


def build_rows(columns: Iterable[str], rows: Sequence[Sequence[Any]], cap: int) -> QueryRows:
    """Turn DBAPI tuples into dicts, keeping at most ``cap`` rows.

    A dict cannot hold two ``id`` columns, so repeats become ``id_2``, ``id_3``, ...
    """
    names: list[str] = []
    for column in columns:
        name, n = column, 1
        while name in names:
            n += 1
            name = f"{column}_{n}"
        names.append(name)
    result = QueryRows(dict(zip(names, row, strict=False)) for row in rows[:cap])
    result.truncated = len(rows) > cap
    if result.truncated:
        logger.warning("Result truncated to max_result_size=%d rows", cap)
    return result


class BaseDriver(DatabaseDriver):
    """
    Base database driver with common functionality.

    A driver owns one connection. Calls from several threads are safe and run one
    at a time; use one driver per worker for parallel queries.
    
    Provides:
    - Connection management
    - Query execution with timeouts
    - Schema caching
    - Error handling
    """
    
    def __init__(self, config: dict[str, Any]):
        """
        Initialize base driver.
        
        Args:
            config: Database configuration
        """
        self.config = config
        self.connection: Any = None
        self.schema_cache: dict[str, dict[str, str]] | None = None
        self.schema_cache_time = 0.0
        self.schema_cache_ttl = config.get('schema_ttl', 3600)
        # Index descriptions per table, filled in by fetch_schema()
        self.indexes: dict[str, list[str]] = {}
        self._connection_time: float | None = None
        self._lock = threading.RLock()
        self._in_transaction = False
        
    @contextmanager
    def transaction(self):
        """Run every statement in the block atomically: commit at the end or roll back."""
        with self._lock:
            if self._in_transaction:
                raise ExecutionError("Transactions cannot be nested")
            try:
                self._begin_transaction()
                self._in_transaction = True
                yield
                self._commit_transaction()
            except Exception as e:
                self._rollback_transaction()
                raise ExecutionError(f"Transaction failed: {str(e)}") from e
            finally:
                self._in_transaction = False
    
    def execute_native_query(self, 
                           query: str, 
                           params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """
        Execute a native query with parameters.
        
        Args:
            query: Native query string with parameter placeholders
            params: Parameter values for the query
            
        Returns:
            List of result rows as dictionaries
        """
        if not self.connection:
            raise ConnectionError("Not connected to database")

        # Log query for debugging (without params for security)
        logger.debug(f"Executing query: {query[:100]}...")

        start_time = time.time()

        try:
            with self._lock:
                results = self._execute_with_timeout(query, params)

            # Log execution time
            execution_time = time.time() - start_time
            logger.info(f"Query executed in {execution_time:.2f}s")

            return results

        except (ExecutionError, ConnectionError):
            # Drivers already surface a generic, caller-safe message and log the
            # raw detail at debug level — never re-wrap it (that would leak the
            # underlying DB error string back to the caller).
            raise
        except Exception as e:
            # Full detail to the driver log only; the caller gets a generic
            # message so raw DB internals never leak.
            logger.debug("Query execution failed", exc_info=True)
            raise ExecutionError("query execution failed") from e
    
    @staticmethod
    def _returns_rows(query: str) -> bool:
        """Best-effort check for a row-returning statement from its leading verb.

        Drives fetch strategy (streaming cursor vs. affected-row count) without
        executing the query first. Leading parentheses (``(SELECT ...)``) are
        skipped so wrapped SELECTs are still recognised.
        """
        stripped = query.lstrip()
        while stripped.startswith("("):
            stripped = stripped[1:].lstrip()
        if not stripped:
            return False
        first = stripped.split(None, 1)[0].upper()
        return first in {
            "SELECT",
            "WITH",
            "VALUES",
            "TABLE",
            "SHOW",
            "EXPLAIN",
            "DESCRIBE",
            "DESC",
        }

    def fetch_schema(self) -> dict[str, dict[str, str]]:
        """
        Fetch database schema with caching.
        
        Returns:
            Dictionary mapping table names to column info
        """
        age = time.time() - self.schema_cache_time
        if self.schema_cache is not None and age < self.schema_cache_ttl:
            logger.debug("Using cached schema")
            return self.schema_cache
        
        logger.info("Fetching database schema")
        
        try:
            with self._lock:
                schema = self._fetch_schema_impl()
            
            # Cache the schema
            self.schema_cache = schema
            self.schema_cache_time = time.time()
            
            logger.info(f"Schema fetched: {len(schema)} tables")
            return schema
            
        except Exception as e:
            logger.error(f"Failed to fetch schema: {str(e)}")
            raise SchemaError(f"Failed to fetch schema: {str(e)}") from e
    
    def validate_table_name(self, table_name: str) -> bool:
        """Whether exactly this table exists (the name itself is not cleaned up)."""
        return table_name in self.fetch_schema()
    
    def validate_column_name(self, table_name: str, column_name: str) -> bool:
        """Whether exactly this column exists in the table."""
        return column_name in self.fetch_schema().get(table_name, {})
    
    def get_connection_info(self) -> dict[str, Any]:
        """Get connection information (for debugging, minus secrets)."""
        info = {
            'driver': self.__class__.__name__,
            'host': self.config.get('host', 'N/A'),
            'port': self.config.get('port', 'N/A'),
            'database': self.config.get('database', 'N/A'),
            'connected': self.connection is not None,
            'connection_time': self._connection_time,
            'schema_tables': len(self.schema_cache) if self.schema_cache else 0
        }
        
        # Add driver-specific info
        info.update(self._get_driver_info())
        
        return info
    
    def invalidate_schema_cache(self):
        """Invalidate the schema cache."""
        self.schema_cache = None
        self.schema_cache_time = 0
        logger.info("Schema cache invalidated")
    
    def ping(self) -> bool:
        """Check if connection is alive."""
        try:
            # Simple query to test connection
            self.execute_native_query("SELECT 1")
            return True
        except Exception:
            return False
    
    def reconnect(self):
        """Reconnect to the database."""
        logger.info("Attempting to reconnect")
        self.disconnect()
        self.connect()
    
    # Abstract methods to be implemented by subclasses
    
    @abstractmethod
    def _execute_with_timeout(
        self, query: str, params: dict[str, Any] | None
    ) -> list[dict[str, Any]]:
        """Execute query with timeout (implementation specific)."""
        pass
    
    @abstractmethod
    def _fetch_schema_impl(self) -> dict[str, dict[str, str]]:
        """Fetch schema implementation."""
        pass
    
    @abstractmethod
    def _begin_transaction(self):
        """Begin a transaction."""
        pass
    
    @abstractmethod
    def _commit_transaction(self):
        """Commit a transaction."""
        pass
    
    @abstractmethod
    def _rollback_transaction(self):
        """Rollback a transaction."""
        pass
    
    @abstractmethod
    def _get_driver_info(self) -> dict[str, Any]:
        """Get driver-specific information."""
        pass
