"""Secure PostgreSQL driver implementation."""

from __future__ import annotations

import logging
import time
import uuid
from pathlib import Path
from typing import Any

import psycopg2
from psycopg2 import DatabaseError, sql
from psycopg2.extensions import ISOLATION_LEVEL_READ_COMMITTED, libpq_version

from ..core.exceptions import ConnectionError, ExecutionError
from ..security.sql_guard import GuardError, primary_operation
from .base_driver import BaseDriver, build_rows

logger = logging.getLogger(__name__)


class PostgreSQLDriver(BaseDriver):
    """
    PostgreSQL database driver with security enhancements.

    Features:
    - Parameterized queries with proper escaping
    - SSL/TLS enforcement
    - Statement timeout enforcement
    - Prepared statements
    - EXPLAIN ANALYZE integration

    Config keys beyond the common ones: ``sslmode``, ``sslrootcert``, ``schema``
    (defaults to the connection's current schema) and ``read_only``.
    """
    
    dialect = "postgres"

    def __init__(self, config: dict[str, Any]):
        """Initialize PostgreSQL driver."""
        super().__init__(config)
        self._prepared_statements: dict[str, str] = {}
        
    def _connect_params(self) -> dict[str, Any]:
        """Assemble psycopg2 connect kwargs with TLS and timeouts enforced.

        TLS defaults to ``sslmode=verify-full`` (full hostname + chain
        verification) and is *never* silently downgraded — a caller must set an
        explicit ``sslmode`` in config to relax it. ``statement_timeout`` is
        pushed server-side via the ``options`` startup parameter.
        """
        options = [f"-c statement_timeout={self.config.get('query_timeout', 30)}s"]
        if self.config.get('read_only'):
            options.append("-c default_transaction_read_only=on")
        params: dict[str, Any] = {
            'host': self.config.get('host'),
            'port': self.config.get('port', 5432),
            'database': self.config.get('database'),
            'user': self.config.get('username'),
            'password': self.config.get('password'),
            'connect_timeout': self.config.get('connection_timeout', 10),
            'application_name': 'CogniDB',
            'options': " ".join(options),
            # Fail closed on TLS: full verification unless explicitly overridden.
            'sslmode': self.config.get('sslmode', 'verify-full'),
        }

        # Root CA — accept the new `sslrootcert` key and the legacy
        # `ssl_ca_cert` alias; either wires the trust anchor (no downgrade).
        sslrootcert = self.config.get('sslrootcert') or self.config.get('ssl_ca_cert')
        if sslrootcert:
            params['sslrootcert'] = sslrootcert
        elif (
            params['sslmode'] == 'verify-full'
            and libpq_version() >= 160000
            and not (Path.home() / '.postgresql' / 'root.crt').exists()
        ):
            # Without a private CA, libpq fails before connecting. The operating
            # system's CAs cover hosted databases and are just as strict.
            params['sslrootcert'] = 'system'
        if self.config.get('ssl_client_cert'):
            params['sslcert'] = self.config['ssl_client_cert']
        if self.config.get('ssl_client_key'):
            params['sslkey'] = self.config['ssl_client_key']

        return params

    def connect(self) -> None:
        """Establish connection to PostgreSQL database."""
        try:
            self.connection = psycopg2.connect(**self._connect_params())
            self.connection.set_isolation_level(ISOLATION_LEVEL_READ_COMMITTED)
            self._connection_time = time.time()
            self._prepared_statements.clear()

            with self.connection.cursor() as cursor:
                cursor.execute("SET TIME ZONE 'UTC'")
                cursor.execute("SET lock_timeout = '5s'")
                cursor.execute("SET idle_in_transaction_session_timeout = '60s'")
                if self.config.get('schema'):
                    cursor.execute(
                        sql.SQL("SET search_path TO {}").format(
                            sql.Identifier(self.config['schema'])
                        )
                    )
            self.connection.commit()
            
            logger.info(f"Connected to PostgreSQL database: {self.config.get('database')}")
            
        except DatabaseError as e:
            logger.error(f"PostgreSQL connection failed: {str(e)}")
            hint = ""
            if "ssl" in str(e).lower() or "certificate" in str(e).lower():
                hint = (
                    " (TLS with certificate checks is the default; for a local server "
                    "without TLS set ssl_enabled: false, or sslmode on the driver)"
                )
            raise ConnectionError(f"Failed to connect to PostgreSQL: {str(e)}{hint}") from e
    
    def disconnect(self) -> None:
        """Close the database connection."""
        if self.connection is not None:
            try:
                self.connection.close()
                logger.info("Disconnected from PostgreSQL database")
            except Exception as e:
                logger.error(f"Error closing connection: {str(e)}")
            finally:
                self.connection = None
                self._connection_time = None
    
    def _execute_with_timeout(self,
                            query: str,
                            params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Execute a query, streaming row-returning results to the cap.

        A SELECT runs through a *server-side named cursor*, so the backend holds the
        result set and only ``cap + 1`` rows are ever pulled. Other statements use an
        ordinary client cursor.
        """
        if self.connection is None or self.connection.closed:
            self.connect()
        try:
            return self._run(query, params)
        except Exception as e:
            lost = bool(self.connection.closed)
            if not lost:
                self._end_transaction(commit=False)
            # Full detail to the driver log only; the caller gets a generic
            # message so raw DB internals never leak.
            logger.debug("PostgreSQL execution failed: %s", e, exc_info=True)
            if lost is True and self._streams(query) and not self._in_transaction:
                # The server dropped an idle connection (restart, failover, timeout).
                # A read has no side effects, so run it once on a new connection.
                self.connect()
                try:
                    return self._run(query, params)
                except Exception as retry_error:
                    self._end_transaction(commit=False)
                    raise ExecutionError("query execution failed") from retry_error
            raise ExecutionError("query execution failed") from e

    def _run(self, query: str, params: Any) -> list[dict[str, Any]]:
        max_results = int(self.config.get('max_result_size', 10000))
        streams = self._streams(query)
        if streams:
            cursor = self.connection.cursor(name=f"cognidb_ss_{uuid.uuid4().hex}")
            cursor.itersize = max_results
        else:
            cursor = self.connection.cursor()
        try:
            if params is not None:
                cursor.execute(query, params)
            else:
                cursor.execute(query)
            if not streams and cursor.description is None:
                result: list[dict[str, Any]] = [{'affected_rows': cursor.rowcount}]
            else:
                # Pull one past the cap so truncation is detectable, never more.
                rows = cursor.fetchmany(max_results + 1)
                result = build_rows([d[0] for d in cursor.description], rows, max_results)
        finally:
            if not self.connection.closed:
                try:
                    cursor.close()
                except DatabaseError:  # a failed transaction refuses CLOSE too
                    logger.debug("cursor close failed", exc_info=True)
        # Also after a SELECT: an open transaction would block VACUUM and make the
        # server drop the connection after idle_in_transaction_session_timeout.
        self._end_transaction(commit=True)
        return result

    def _end_transaction(self, *, commit: bool) -> None:
        if self._in_transaction:
            return
        if commit:
            self.connection.commit()
        else:
            self.connection.rollback()

    @classmethod
    def _streams(cls, query: str) -> bool:
        """Whether Postgres can declare a cursor for the statement."""
        verb = query.lstrip(" \t\r\n(").split(None, 1)[0:1]
        if not verb:
            return False
        if verb[0].upper() == "WITH":
            try:
                return primary_operation(query, "postgres") == "SELECT"
            except GuardError:
                return False
        return verb[0].upper() in {"SELECT", "VALUES", "TABLE"}
    
    def execute_prepared(self, 
                        name: str,
                        query: str,
                        params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Execute a prepared statement (``$1``, ``$2``, ... mark its parameters)."""
        with self._lock:
            if self.connection is None or self.connection.closed:
                self.connect()
            max_results = int(self.config.get('max_result_size', 10000))
            values = list(params.values()) if params else []
            try:
                with self.connection.cursor() as cursor:
                    if self._prepared_statements.get(name) != query:
                        if name in self._prepared_statements:
                            cursor.execute(sql.SQL("DEALLOCATE {}").format(sql.Identifier(name)))
                        cursor.execute(
                            sql.SQL("PREPARE {} AS ").format(sql.Identifier(name)) + sql.SQL(query)
                        )
                    call = sql.SQL("EXECUTE {}").format(sql.Identifier(name))
                    if values:
                        call += sql.SQL(" ({})").format(
                            sql.SQL(', ').join(sql.Placeholder() * len(values))
                        )
                    cursor.execute(call, values or None)
                    if cursor.description:
                        result: list[dict[str, Any]] = build_rows(
                            [d[0] for d in cursor.description],
                            cursor.fetchmany(max_results + 1),
                            max_results,
                        )
                    else:
                        result = [{'affected_rows': cursor.rowcount}]
                self._end_transaction(commit=True)
                self._prepared_statements[name] = query
                return result
            except Exception as e:
                logger.debug("Prepared statement failed: %s", e, exc_info=True)
                if not self.connection.closed:
                    self._end_transaction(commit=False)
                raise ExecutionError("query execution failed") from e
    
    def explain_query(self, query: str, analyze: bool = False) -> dict[str, Any]:
        """Get query execution plan."""
        explain_query = f"EXPLAIN {'ANALYZE' if analyze else ''} {query}"
        
        try:
            results = self.execute_native_query(explain_query)
            return {
                'plan': results,
                'query': query
            }
        except Exception as e:
            raise ExecutionError(f"Failed to explain query: {str(e)}") from e
    
    def _fetch_schema_impl(self) -> dict[str, dict[str, str]]:
        """Fetch tables and views of the current schema."""
        if self.connection is None or self.connection.closed:
            self.connect()
        columns_query = """
        SELECT c.table_name, c.column_name, c.data_type, c.udt_name,
               c.character_maximum_length, c.numeric_precision, c.numeric_scale, c.is_nullable
        FROM information_schema.columns c
        JOIN information_schema.tables t USING (table_schema, table_name)
        WHERE c.table_schema = current_schema()
          AND t.table_type IN ('BASE TABLE', 'VIEW', 'FOREIGN')
        ORDER BY c.table_name, c.ordinal_position
        """
        # pg_constraint, because information_schema hides constraints from a role
        # that only has SELECT, which is the role CogniDB recommends.
        keys_query = """
        SELECT con.contype::text, rel.relname, a.attname, frel.relname, fa.attname
        FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        CROSS JOIN LATERAL unnest(con.conkey, con.confkey) AS k(col, fcol)
        JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.col
        LEFT JOIN pg_class frel ON frel.oid = con.confrelid
        LEFT JOIN pg_attribute fa ON fa.attrelid = con.confrelid AND fa.attnum = k.fcol
        WHERE rel.relnamespace = current_schema()::regnamespace AND con.contype IN ('p', 'f')
        ORDER BY con.contype DESC
        """
        indexes_query = """
        SELECT tablename, indexname FROM pg_indexes
        WHERE schemaname = current_schema() AND indexname NOT LIKE '%_pkey'
        ORDER BY tablename, indexname
        """
        schema: dict[str, dict[str, str]] = {}
        indexes: dict[str, list[str]] = {}
        try:
            with self.connection.cursor() as cursor:
                cursor.execute(columns_query)
                for table, column, dtype, udt, length, precision, scale, nullable in cursor:
                    if dtype in ('USER-DEFINED', 'ARRAY'):
                        dtype = udt
                    elif length:
                        dtype += f"({length})"
                    elif dtype == 'numeric' and precision:
                        dtype += f"({precision},{scale})" if scale else f"({precision})"
                    if nullable == 'NO':
                        dtype += ' NOT NULL'
                    schema.setdefault(table, {})[column] = dtype

                cursor.execute(keys_query)
                for kind, table, column, ref_table, ref_column in cursor:
                    if column in schema.get(table, {}):
                        schema[table][column] += (
                            ' PRIMARY KEY' if kind == 'p'
                            else f' REFERENCES {ref_table}({ref_column})'
                        )

                cursor.execute(indexes_query)
                for table, index in cursor:
                    indexes.setdefault(table, []).append(index)
        finally:
            if not self.connection.closed:
                self._end_transaction(commit=False)
        self.indexes = indexes
        return schema
    
    def _begin_transaction(self):
        """Begin a transaction (psycopg2 opens it with the first statement)."""
        if self.connection is None or self.connection.closed:
            self.connect()
    
    def _commit_transaction(self):
        """Commit a transaction."""
        self.connection.commit()
    
    def _rollback_transaction(self):
        """Rollback a transaction."""
        if self.connection is not None and not self.connection.closed:
            self.connection.rollback()
    
    def _get_driver_info(self) -> dict[str, Any]:
        """Get PostgreSQL-specific information."""
        info = {
            'server_version': None,
            'connection_id': None,
            'current_schema': None,
            'encoding': None
        }
        
        if self.connection and not self.connection.closed:
            try:
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT 
                        version(),
                        pg_backend_pid(),
                        current_schema(),
                        pg_encoding_to_char(encoding)
                    FROM pg_database
                    WHERE datname = current_database()
                """)
                result = cursor.fetchone()
                info['server_version'] = result[0]
                info['connection_id'] = result[1]
                info['current_schema'] = result[2]
                info['encoding'] = result[3]
                cursor.close()
                self._end_transaction(commit=False)
            except Exception:  # noqa: S110 - server metadata is optional; absence is non-fatal
                pass
        
        return info
    
    @property
    def supports_transactions(self) -> bool:
        """PostgreSQL supports transactions."""
        return True
    
    @property
    def supports_schemas(self) -> bool:
        """PostgreSQL supports schemas."""
        return True
