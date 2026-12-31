"""SQLite database driver — local demos and tests without a server."""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path
from typing import Any

from ..core.exceptions import ConnectionError, ExecutionError
from .base_driver import BaseDriver, build_rows

logger = logging.getLogger(__name__)


class SQLiteDriver(BaseDriver):
    """SQLite adapter for CogniDB (file or :memory:)."""

    dialect = "sqlite"

    def __init__(self, config: dict[str, Any]):
        super().__init__(config)
        # Accept database path via database/path/host keys
        self.db_path = (
            config.get("database")
            or config.get("path")
            or config.get("host")
            or ":memory:"
        )

    def connect(self) -> None:
        try:
            if self.db_path != ":memory:":
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            self.connection = sqlite3.connect(
                self.db_path,
                check_same_thread=False,
                timeout=float(self.config.get("query_timeout", 30)),
            )
            if self.config.get("read_only"):
                self.connection.execute("PRAGMA query_only = ON")
            self._connection_time = time.time()
            logger.info("Connected to SQLite database: %s", self.db_path)
        except Exception as e:
            raise ConnectionError(f"Failed to connect to SQLite: {e}") from e

    def disconnect(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None
            self._connection_time = None
            logger.info("Disconnected from SQLite")

    def _execute_with_timeout(
        self, query: str, params: Any | None = None
    ) -> list[dict[str, Any]]:
        if self.connection is None:
            raise ConnectionError("Not connected to SQLite")

        max_results = int(self.config.get("max_result_size", 10000))
        timeout = float(self.config.get("query_timeout", 30))

        # connect(timeout=...) only bounds the wait for a lock. SQLite calls this
        # handler every N virtual-machine steps and aborts the query once it returns
        # true, so a runaway query cannot pin a core forever.
        deadline = time.monotonic() + timeout
        self.connection.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)

        cur = self.connection.cursor()
        try:
            # Bind via the DBAPI — params may be a sequence (?) or mapping
            # (:name); values are never string-formatted into the SQL.
            if params is not None:
                cur.execute(query, params)
            else:
                cur.execute(query)
            if cur.description:
                # Stop one past the cap: memory stays bounded even for an
                # effectively unbounded result set.
                rows = cur.fetchmany(max_results + 1)
                result = build_rows([d[0] for d in cur.description], rows, max_results)
                cur.close()
                if self.connection.in_transaction and not self._in_transaction:
                    self.connection.commit()  # INSERT ... RETURNING
                return result
            if not self._in_transaction:
                self.connection.commit()
            return [{"affected_rows": cur.rowcount}]
        except Exception as e:
            if not self._in_transaction:
                self.connection.rollback()
            # Full detail to the driver log only; the caller gets a generic
            # message so raw DB internals never leak.
            logger.debug("SQLite execution failed: %s", e, exc_info=True)
            raise ExecutionError("query execution failed") from e
        finally:
            cur.close()
            self.connection.set_progress_handler(None, 0)

    def _fetch_schema_impl(self) -> dict[str, dict[str, str]]:
        if self.connection is None:
            raise ConnectionError("Not connected")
        cur = self.connection.cursor()
        cur.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') "
            "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'"
        )
        schema: dict[str, dict[str, str]] = {}
        indexes: dict[str, list[str]] = {}
        for (table,) in cur.fetchall():
            cur.execute("SELECT name, type, pk FROM pragma_table_info(?)", (table,))
            columns = {
                name: f"{ctype} PRIMARY KEY".strip() if pk else ctype
                for name, ctype, pk in cur.fetchall()
            }
            cur.execute('SELECT "from", "table", "to" FROM pragma_foreign_key_list(?)', (table,))
            for column, ref_table, ref_column in cur.fetchall():
                if column in columns:
                    columns[column] += f" REFERENCES {ref_table}({ref_column or 'id'})"
            schema[table] = columns
            cur.execute("SELECT name FROM pragma_index_list(?) WHERE origin = 'c'", (table,))
            names = [name for (name,) in cur.fetchall()]
            if names:
                indexes[table] = names
        cur.close()
        self.indexes = indexes
        return schema

    @property
    def supports_transactions(self) -> bool:
        return True

    @property
    def supports_schemas(self) -> bool:
        return False

    def _get_driver_info(self) -> dict[str, Any]:
        return {"driver": "sqlite", "path": self.db_path, "sqlite_version": sqlite3.sqlite_version}

    def _begin_transaction(self) -> None:
        if self.connection:
            self.connection.execute("BEGIN")

    def _commit_transaction(self) -> None:
        if self.connection:
            self.connection.commit()

    def _rollback_transaction(self) -> None:
        if self.connection:
            self.connection.rollback()
