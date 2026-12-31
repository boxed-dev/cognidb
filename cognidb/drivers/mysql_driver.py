"""Secure MySQL driver implementation."""

from __future__ import annotations

import logging
import ssl
import time
from typing import Any

import mysql.connector
from mysql.connector import Error

from ..core.exceptions import ConnectionError, ExecutionError
from .base_driver import BaseDriver, build_rows

logger = logging.getLogger(__name__)


class MySQLDriver(BaseDriver):
    """
    MySQL database driver with security enhancements.
    
    Features:
    - Parameterized queries only
    - SSL/TLS support
    - Query timeout enforcement
    - Automatic reconnection
    """
    
    dialect = "mysql"

    def __init__(self, config: dict[str, Any]):
        """Initialize MySQL driver."""
        super().__init__(config)

    def _connection_config(self) -> dict[str, Any]:
        """Assemble the connect kwargs, with TLS enforced when enabled.

        With SSL on we require a verified certificate *and* hostname identity
        (``ssl_verify_identity``) — no silent downgrade to an unverified channel.
        With SSL off the connector still encrypts when the server offers it, but
        nothing is verified. (Refusing TLS outright would also refuse MySQL 8's
        default login, which will not send a password over plain text.)
        """
        config: dict[str, Any] = {
            'host': self.config.get('host'),
            'port': self.config.get('port') or 3306,
            'database': self.config.get('database'),
            'user': self.config.get('username'),
            'password': self.config.get('password'),
            # Each statement is its own transaction. Otherwise the first SELECT pins
            # a REPEATABLE READ snapshot and later ones never see new rows.
            'autocommit': True,
            # Otherwise a hostile server could ask for files from this machine.
            'allow_local_infile': False,
            'sql_mode': 'TRADITIONAL',
            'time_zone': '+00:00',
            'connection_timeout': self.config.get('connection_timeout', 10),
        }

        if self.config.get('ssl_enabled'):
            config['ssl_disabled'] = False
            config['ssl_verify_cert'] = True
            config['ssl_verify_identity'] = True
            # Verification needs a CA file; the system's covers hosted databases.
            ca = self.config.get('ssl_ca_cert') or ssl.get_default_verify_paths().cafile
            if ca:
                config['ssl_ca'] = ca
            if self.config.get('ssl_client_cert'):
                config['ssl_cert'] = self.config['ssl_client_cert']
            if self.config.get('ssl_client_key'):
                config['ssl_key'] = self.config['ssl_client_key']

        return config

    def connect(self) -> None:
        """Establish connection to MySQL database."""
        try:
            self.connection = mysql.connector.connect(**self._connection_config())
            self._connection_time = time.time()
            if self.config.get('read_only'):
                self.connection.cmd_query("SET SESSION TRANSACTION READ ONLY")
            
            logger.info(f"Connected to MySQL database: {self.config.get('database')}")
            
        except Error as e:
            logger.error(f"MySQL connection failed: {str(e)}")
            raise ConnectionError(f"Failed to connect to MySQL: {str(e)}") from e
    
    def disconnect(self) -> None:
        """Close the database connection."""
        if self.connection:
            try:
                self.connection.close()
                logger.info("Disconnected from MySQL database")
            except Error as e:
                logger.error(f"Error closing connection: {str(e)}")
            finally:
                self.connection = None
                self._connection_time = None

    def _ensure_connected(self) -> None:
        if self.connection is not None and self.connection.is_connected():
            return
        if self._in_transaction:
            raise ConnectionError("Connection lost during a transaction")
        self.connect()
    
    def _execute_with_timeout(self,
                            query: str,
                            params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Execute a query, streaming row-returning results to the cap.

        Row-returning statements use an *unbuffered* (streaming) cursor plus a
        session ``MAX_EXECUTION_TIME`` bound, and are pulled with
        ``fetchmany(cap + 1)`` — the result set is never fully materialised, so
        the ``fetchall()``-then-slice DoS is killed at the fetch. Params are
        handed to ``cursor.execute`` unchanged (DBAPI binding, never formatted).
        """
        max_results = int(self.config.get('max_result_size', 10000))
        self._ensure_connected()
        cursor = None
        try:
            streams = self._returns_rows(query)
            if streams:
                # Bound SELECT runtime (ms) and, unless the query has its own LIMIT,
                # row count on the server.
                timeout = int(self.config.get('query_timeout', 30))
                self.connection.cmd_query(
                    f"SET SESSION MAX_EXECUTION_TIME={timeout * 1000}, "
                    f"SESSION SQL_SELECT_LIMIT={max_results + 1}"
                )
            # Unbuffered for reads: rows stream from the server on demand.
            cursor = self.connection.cursor(buffered=not streams)
            if params is not None:
                cursor.execute(query, params)
            else:
                cursor.execute(query)
            if cursor.description is None:
                return [{'affected_rows': cursor.rowcount}]

            # Pull one past the cap so truncation is detectable, never more.
            rows = cursor.fetchmany(max_results + 1)
            result = build_rows([d[0] for d in cursor.description], rows, max_results)
            if result.truncated:
                # Unread rows would make the next query on this connection fail.
                while cursor.fetchmany(1000):
                    pass
            return result

        except Error as e:
            # Full detail to the driver log only; the caller gets a generic
            # message so raw DB internals never leak.
            logger.debug("MySQL execution failed: %s", e, exc_info=True)
            raise ExecutionError("query execution failed") from e
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Error:
                    logger.debug("cursor close failed", exc_info=True)

    def _fetch_schema_impl(self) -> dict[str, dict[str, str]]:
        """Fetch MySQL schema using INFORMATION_SCHEMA."""
        self._ensure_connected()
        columns_query = """
        SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_KEY
        FROM INFORMATION_SCHEMA.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE()
        ORDER BY TABLE_NAME, ORDINAL_POSITION
        """
        keys_query = """
        SELECT TABLE_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME
        FROM INFORMATION_SCHEMA.KEY_COLUMN_USAGE
        WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_NAME IS NOT NULL
        """
        indexes_query = """
        SELECT TABLE_NAME, INDEX_NAME, GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX)
        FROM INFORMATION_SCHEMA.STATISTICS
        WHERE TABLE_SCHEMA = DATABASE() AND INDEX_NAME != 'PRIMARY'
        GROUP BY TABLE_NAME, INDEX_NAME
        """
        schema: dict[str, dict[str, str]] = {}
        indexes: dict[str, list[str]] = {}
        cursor = self.connection.cursor(buffered=True)
        try:
            cursor.execute(columns_query)
            for table, column, column_type, nullable, key in cursor.fetchall():
                col_type = column_type.decode() if isinstance(column_type, bytes) else column_type
                if nullable == 'NO':
                    col_type += ' NOT NULL'
                if key == 'PRI':
                    col_type += ' PRIMARY KEY'
                schema.setdefault(table, {})[column] = col_type

            cursor.execute(keys_query)
            for table, column, ref_table, ref_column in cursor.fetchall():
                if column in schema.get(table, {}):
                    schema[table][column] += f' REFERENCES {ref_table}({ref_column})'

            cursor.execute(indexes_query)
            for table, index, columns in cursor.fetchall():
                indexes.setdefault(table, []).append(f"{index} ({columns})")
        finally:
            cursor.close()
        self.indexes = indexes
        return schema
    
    def _begin_transaction(self):
        """Begin a transaction."""
        self._ensure_connected()
        self.connection.start_transaction()
    
    def _commit_transaction(self):
        """Commit a transaction."""
        self.connection.commit()
    
    def _rollback_transaction(self):
        """Rollback a transaction."""
        if self.connection is not None and self.connection.is_connected():
            self.connection.rollback()
    
    def _get_driver_info(self) -> dict[str, Any]:
        """Get MySQL-specific information."""
        info = {
            'server_version': None,
            'connection_id': None,
            'character_set': None
        }
        
        if self.connection and self.connection.is_connected():
            try:
                cursor = self.connection.cursor()
                cursor.execute("SELECT VERSION(), CONNECTION_ID(), @@character_set_database")
                result = cursor.fetchone()
                info['server_version'] = result[0]
                info['connection_id'] = result[1]
                info['character_set'] = result[2]
                cursor.close()
            except Exception:  # noqa: S110 - server metadata is optional; absence is non-fatal
                pass
        
        return info
    
    @property
    def supports_transactions(self) -> bool:
        """MySQL supports transactions."""
        return True
    
    @property
    def supports_schemas(self) -> bool:
        """MySQL supports schemas (databases)."""
        return True