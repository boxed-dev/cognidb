"""Secure query pipeline — deep module for NL→SQL→execute.

Enforcement is delegated to the sqlglot AST guard (`cognidb.security.sql_guard`),
which is the single source of parsing truth. The default generation mode is
``intent`` (deterministic render with bound parameters); raw free-form LLM SQL is
opt-in behind ``allow_dangerous_sql`` because it cannot be parameterized.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..core.exceptions import (
    CogniDBError,
    ExecutionError,
    IntentError,
    SecurityError,
    TranslationError,
    ValidationError,
)
from ..intent import render_sql, resolve_intent
from ..intent.resolver import table_columns
from ..schema.linking import link_schema
from ..security import sql_guard
from ..security.access_control import Permission
from ..security.sql_guard import GuardError
from ..security.statement_policy import StatementPolicy

logger = logging.getLogger(__name__)

_Params = Sequence[Any] | None


class _Driver(Protocol):
    def execute_native_query(
        self, query: str, params: _Params = None
    ) -> list[dict[str, Any]]: ...


class _Generator(Protocol):
    def generate_sql(
        self, natural_language: str, schema: dict[str, Any], examples: Any = None
    ) -> str: ...

    def explain_query(self, sql: str, schema: dict[str, Any]) -> str: ...


class _Validator(Protocol):
    allowed_operations: Any


class _Sanitizer(Protocol):
    def sanitize_natural_language(self, text: str) -> str: ...


def _acl_name(table: Any) -> str:
    """Name used for access-control matching: schema-qualified key if the table
    carries a schema/catalog, else the bare name (so `evil.users` != `users`)."""
    return table.key if (table.db or table.catalog) else table.name


def _infer_dialect(driver: Any) -> str | None:
    name = type(driver).__name__.lower()
    if "sqlite" in name:
        return "sqlite"
    if "postgres" in name or "pg" in name:
        return "postgres"
    if "mysql" in name or "maria" in name:
        return "mysql"
    return getattr(driver, "dialect", None)


class _CannotRepair(Exception):
    """The generator has no way to try again; report the original failure."""


def _repairable_problem(error: Exception) -> str | None:
    """What to tell the model about ``error``, or None when retrying cannot help.

    Database messages go to the model provider, so only errors about the statement
    itself (unknown name, syntax, types) are passed on. Timeouts, lost connections
    and errors that may quote row data are not.
    """
    if isinstance(error, IntentError):
        return str(error)
    cause = error.__cause__ if isinstance(error, ExecutionError) else None
    if cause is not None:
        sqlstate = getattr(cause, "pgcode", None) or getattr(cause, "sqlstate", None)
        if isinstance(sqlstate, str):
            # 42xxx: syntax error or access rule; MySQL files ambiguity under 23000/1052.
            errno = getattr(cause, "errno", None)
            denied = sqlstate == "42501" or errno in (1044, 1142, 1143, 1370)
            if (sqlstate.startswith("42") or errno == 1052) and not denied:
                return str(cause)
            return None
        if isinstance(cause, sqlite3.OperationalError) and "interrupted" not in str(cause):
            return None if "locked" in str(cause) else str(cause)
        return None
    if isinstance(error, (ValueError, ValidationError, ExecutionError, TranslationError)):
        return None
    return str(error)  # a custom driver's own exception


@dataclass
class QueryResult:
    success: bool
    query: str
    sql: str | None = None
    results: list[dict[str, Any]] = field(default_factory=list)
    row_count: int = 0
    explanation: str | None = None
    error: str | None = None
    execution_ms: float | None = None
    schema_strategy: str | None = None
    repaired: bool = False
    # True when a row limit cut the result short, so totals must not be trusted.
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "success": self.success,
            "query": self.query,
            "sql": self.sql,
            "results": self.results,
            "row_count": self.row_count,
            "execution_time": self.execution_ms,
            "repaired": self.repaired,
            "schema_strategy": self.schema_strategy,
            "truncated": self.truncated,
        }
        if self.explanation is not None:
            d["explanation"] = self.explanation
        if self.error is not None:
            d["error"] = self.error
        return d


class SecureQueryPipeline:
    """Single deep interface for safe NL2SQL execution.

    1. Sanitize NL
    2. Link schema context
    3. Generate SQL: intent → deterministic parameterized render (default), or
       free-form LLM SQL (opt-in via ``allow_dangerous_sql``)
    4. Guard: AST statement gating (single SELECT / policy ops, no DDL/admin/CTE-write)
    5. Fail-closed table/column access control
    6. Execute with bound parameters; optional single repair when the query itself is
       at fault. A repair stays in the same mode and passes the same checks.
    7. Audit
    """

    def __init__(
        self,
        *,
        driver: _Driver,
        generator: _Generator,
        validator: _Validator,
        sanitizer: _Sanitizer,
        schema: dict[str, Any],
        dialect: str | None = None,
        access_controller: Any | None = None,
        enable_access_control: bool = False,
        few_shot_examples: Any = None,
        audit_path: str | None = None,
        enable_audit: bool = True,
        policy: StatementPolicy | None = None,
        enable_schema_linking: bool = True,
        schema_top_k: int = 8,
        max_schema_tables: int = 40,
        repair_budget: int = 1,
        generation_mode: str = "intent",
        allow_dangerous_sql: bool = False,
    ):
        self.driver = driver
        self.generator = generator
        self.validator = validator
        self.sanitizer = sanitizer
        self.schema = schema
        self.dialect = dialect or _infer_dialect(driver)
        self.access_controller = access_controller
        self.enable_access_control = enable_access_control
        self.few_shot_examples = few_shot_examples
        self.audit_path = Path(audit_path).expanduser() if audit_path else None
        self.enable_audit = enable_audit
        self.policy = policy or StatementPolicy()
        self.enable_schema_linking = enable_schema_linking
        self.schema_top_k = schema_top_k
        self.max_schema_tables = max_schema_tables
        self.repair_budget = max(0, repair_budget)
        self.allow_dangerous_sql = allow_dangerous_sql

        mode = (generation_mode or "intent").strip().lower()
        if mode not in ("free_form", "intent"):
            raise ValueError(
                f"generation_mode must be 'free_form' or 'intent', got {generation_mode!r}"
            )
        if mode == "free_form" and not allow_dangerous_sql:
            raise ValueError(
                "generation_mode='free_form' emits unparameterized LLM SQL and requires "
                "allow_dangerous_sql=True. Prefer generation_mode='intent' (bound parameters)."
            )
        self.generation_mode = mode

        # Keep the (compat) validator's operation list aligned with policy.
        self.validator.allowed_operations = list(self.policy.allowed_operations)

    def run(
        self,
        natural_language_query: str,
        *,
        user_id: str | None = None,
        explain: bool = False,
        sql_override: str | None = None,
    ) -> QueryResult:
        started = time.perf_counter()
        sql_query: str | None = None
        schema_strategy: str | None = None
        repairs = 0
        try:
            question = self._clean_question(natural_language_query)
            visible = self.visible_schema(user_id)
            schema_ctx, schema_strategy = link_schema(
                question,
                visible,
                top_k=self.schema_top_k,
                max_tables=self.max_schema_tables,
                enable=self.enable_schema_linking,
            )
            if sql_override is not None and not self.allow_dangerous_sql:
                raise GuardError(
                    "sql_override supplies raw, unparameterized SQL and requires "
                    "allow_dangerous_sql=True"
                )

            if sql_override is None and self.schema and not visible:
                raise SecurityError("Access denied: this user may not read any table")

            budget = 0 if sql_override is not None else self.repair_budget
            failure: Exception | None = None
            problem: str | None = None
            while True:
                try:
                    params: _Params = None
                    if sql_override is not None:
                        sql_query = sql_override.strip()
                    elif self.generation_mode == "intent":
                        sql_query, params = self._via_intent(
                            question, schema_ctx, visible, problem
                        )
                    else:
                        sql_query = self._via_sql(question, schema_ctx, sql_query, problem)
                    self._enforce(sql_query, user_id, bound=params is not None)
                    results = self._execute(sql_query, params)
                    break
                except _CannotRepair:
                    raise failure or ExecutionError("query execution failed") from None
                except SecurityError:
                    raise  # a refusal is final, never something to work around
                except Exception as e:
                    problem = _repairable_problem(e)
                    if problem is None or repairs >= budget:
                        raise
                    failure = e
                    repairs += 1

            truncated = bool(getattr(results, "truncated", False))
            results, truncated = self._apply_row_limit(results, truncated, user_id)
            elapsed = (time.perf_counter() - started) * 1000
            explanation = None
            if explain:
                try:
                    explanation = self.generator.explain_query(sql_query, schema_ctx)
                except Exception as e:
                    logger.warning("Explanation failed: %r", e)
                    explanation = "(explanation unavailable)"

            self._audit(user_id, natural_language_query, sql_query, True, None, repairs > 0)
            return QueryResult(
                success=True,
                query=natural_language_query,
                sql=sql_query,
                results=results,
                row_count=len(results),
                explanation=explanation,
                execution_ms=elapsed,
                schema_strategy=schema_strategy,
                repaired=repairs > 0,
                truncated=truncated,
            )
        except Exception as e:
            self._audit(user_id, natural_language_query, sql_query, False, str(e), False)
            message = str(e)
            if not isinstance(e, (CogniDBError, ValueError)):
                logger.warning("Query failed unexpectedly", exc_info=True)
                message = "The query could not be completed; see the log for details"
            return QueryResult(
                success=False,
                query=natural_language_query,
                sql=sql_query,
                error=message,
                execution_ms=(time.perf_counter() - started) * 1000,
                schema_strategy=schema_strategy,
            )

    def _clean_question(self, text: str) -> str:
        if not isinstance(text, str) or not text.strip():
            raise ValidationError("The question is empty")
        limit = getattr(self.sanitizer, "MAX_NATURAL_LANGUAGE_LENGTH", None)
        if isinstance(limit, int) and len(text) > limit:
            # Cutting it off would silently answer a different question.
            raise ValidationError(f"The question is longer than {limit} characters")
        return self.sanitizer.sanitize_natural_language(text)

    def visible_schema(self, user_id: str | None) -> dict[str, Any]:
        """The schema the model may see: with access control on, only the caller's part."""
        if not self.enable_access_control:
            return self.schema
        self._require_identity(user_id)
        visible_schema = getattr(self.access_controller, "visible_schema", None)
        return visible_schema(user_id, self.schema) if callable(visible_schema) else self.schema

    def _via_intent(
        self,
        question: str,
        schema_ctx: dict[str, Any],
        visible: dict[str, Any],
        problem: str | None,
    ) -> tuple[str, _Params]:
        """NL → QueryIntent (port) → schema check → deterministic parameterized render."""
        if self.dialect is None:
            raise ValueError(
                "generation_mode='intent' requires a dialect (sqlite/postgres/mysql); "
                "pass dialect=... or use a driver whose dialect can be inferred."
            )
        if problem is None:
            generate = getattr(self.generator, "generate_intent", None)
            if not callable(generate):
                raise ValueError(
                    "generation_mode='intent' requires a generator with generate_intent()"
                )
            intent = generate(question, schema_ctx, examples=self.few_shot_examples)
        else:
            # Never fall back to raw SQL here: that would sidestep allow_dangerous_sql.
            repair = getattr(self.generator, "repair_intent", None)
            if not callable(repair):
                raise _CannotRepair
            intent = repair(question, problem, schema_ctx, examples=self.few_shot_examples)

        # Against the caller's part of the schema only, so a hidden column gives the same
        # answer as one that does not exist.
        intent = resolve_intent(intent, visible, expand_star=visible != self.schema)
        check_complexity = getattr(self.validator, "check_complexity", None)
        if callable(check_complexity):
            ok, error = check_complexity(intent)
            if not ok:
                raise ValidationError(error)
        names = set(self.schema)
        for entry in self.schema.values():
            names.update(table_columns(entry))
        rendered = render_sql(intent, dialect=self.dialect, known_names=names)
        return rendered.sql, tuple(rendered.params)

    def _via_sql(
        self,
        question: str,
        schema_ctx: dict[str, Any],
        failed_sql: str | None,
        problem: str | None,
    ) -> str:
        """NL → raw SQL from the model (opt-in), or a corrected version of ``failed_sql``."""
        if problem is None or failed_sql is None:
            return self.generator.generate_sql(
                question, schema_ctx, examples=self.few_shot_examples
            )
        repair = getattr(self.generator, "repair_sql_with_error", None)
        if not callable(repair):
            raise _CannotRepair
        try:
            return repair(failed_sql, problem, schema_ctx)
        except Exception as e:
            raise _CannotRepair from e

    def _require_identity(self, user_id: str | None) -> None:
        if self.access_controller is None or not user_id:
            raise GuardError(
                "Access control is enabled but no access controller or user "
                "identity was provided; denying (fail closed)"
            )

    def _enforce(self, sql: str, user_id: str | None, *, bound: bool = False) -> None:
        """AST security gate + fail-closed access control. Raises on any violation."""
        if bound and self.dialect == "mysql":
            # MySQL's grammar reads the driver's `%s` marker as a modulo operator. The
            # renderer allows `%s` nowhere else, so swap in the marker MySQL knows.
            sql = sql.replace("%s", "?")
        result = sql_guard.analyze(
            sql,
            dialect=self.dialect,
            allowed_operations=frozenset(self.policy.allowed_operations),
            allow_multi_statement=self.policy.allow_multi_statement,
            schema=self.schema,
        )
        if not self.enable_access_control:
            return

        self._require_identity(user_id)
        access: Any = self.access_controller
        if result.unverified_functions:
            raise GuardError(
                "Access control cannot verify what these functions read: "
                + ", ".join(result.unverified_functions)
            )
        for table in result.tables:
            # The schema-qualified key, so `evil.users` is not authorized as `users`.
            key = table.key
            access.check_table_access(user_id, [key])
            for operation in result.operations_by_table.get(key, ()):
                access.check_operation(user_id, Permission[operation], [key])
            columns = {
                *result.columns_by_table.get(key, ()),
                *result.insert_columns_by_table.get(key, ()),
            }
            if columns:
                access.check_column_access(user_id, key, sorted(columns))
            if access.get_row_filters(user_id, key):
                raise SecurityError(
                    f"Access denied to table: {key} has a row_filter, which CogniDB does "
                    "not enforce; use database row-level security"
                )

    def _execute(self, sql: str, params: _Params) -> list[dict[str, Any]]:
        if self.policy.allow_multi_statement and params is None:
            statements = sql_guard.split_statements(sql, self.dialect)
            if len(statements) > 1:
                # DBAPI drivers take one statement at a time; keep the batch atomic.
                with self.driver.transaction():  # type: ignore[attr-defined]
                    return [
                        row for s in statements for row in self.driver.execute_native_query(s)
                    ]
        return self.driver.execute_native_query(sql, params)

    def _apply_row_limit(
        self, rows: list[dict[str, Any]], truncated: bool, user_id: str | None
    ) -> tuple[list[dict[str, Any]], bool]:
        if self.enable_access_control:
            access: Any = self.access_controller
            limit = access.get_resource_limits(user_id)["max_rows"]
            if len(rows) > limit:
                return list(rows[:limit]), True
        return rows, truncated

    def _audit(
        self,
        user_id: str | None,
        nl: str,
        sql: str | None,
        success: bool,
        error: str | None,
        repaired: bool,
    ) -> None:
        if not self.enable_audit:
            return
        record = {
            "ts": time.time(),
            "user_id": user_id,
            "query": str(nl)[:500],
            "sql": (sql or "")[:2000],
            "success": success,
            "error": error,
            "mode": self.policy.mode.value,
            "repaired": repaired,
        }
        # %r keeps a line break in an identifier from forging a second log line. The
        # question itself may be personal, so it only goes to the audit file.
        logger.info(
            "AUDIT user=%r success=%s mode=%s repaired=%s",
            user_id,
            success,
            self.policy.mode.value,
            repaired,
        )
        if self.audit_path:
            try:
                self.audit_path.parent.mkdir(parents=True, exist_ok=True)
                # Questions can contain personal data: owner-only, like the usage file.
                fd = os.open(self.audit_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(json.dumps(record) + "\n")
            except OSError as e:
                logger.warning("Audit write failed: %s", e)
