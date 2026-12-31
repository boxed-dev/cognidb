"""Deterministic QueryIntent -> parameterized SQL renderer (ADR 0006, Contract 2).

Deep module: small public surface (`render_sql`), large internal formatting logic.

Security invariant: **no value is ever interpolated into the SQL string.** Every
value becomes a bound parameter using the dialect placeholder; only structural
integers (LIMIT/OFFSET) are inlined. Identifiers cannot be bound, so each one must
match a strict pattern, or be an exact name from the database's own schema, and is
quoted whenever the engine would otherwise misread it.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass, replace
from typing import Any

from ..core.exceptions import IntentError
from ..core.query_intent import (
    AggregateFunction,
    Aggregation,
    Column,
    ComparisonOperator,
    Condition,
    ConditionGroup,
    JoinCondition,
    JoinType,
    QueryIntent,
)
from .resolver import AGGREGATE_CALL_RE

_ALLOWED_QUERY_TYPES: frozenset[str] = frozenset({
    "SELECT", "AGGREGATE", "COUNT", "DISTINCT", "INSERT",
})

_DDL_FORBIDDEN: frozenset[str] = frozenset({
    "DROP", "CREATE", "ALTER", "TRUNCATE", "GRANT", "REVOKE",
    "RENAME", "REPLACE", "MERGE",
})

_PLACEHOLDER = {"sqlite": "?", "postgres": "%s", "mysql": "%s"}

# SQLite reads an unknown "name" as a string literal; a backquoted one is an error.
_QUOTE = {"sqlite": "`", "postgres": '"', "mysql": "`"}

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PLAIN_RE = re.compile(r"[a-z_][a-z0-9_]*")
# Never accepted, even from the schema: quotes, separators, bind markers, controls.
_UNSAFE_IDENT_RE = re.compile(r"[\"'`\[\].;%?\\\x00-\x1f\x7f]")

# Words at least one supported engine refuses (or misreads: `user` is a function in
# Postgres) as a bare name. Quoting a lowercase name is always harmless.
_RESERVED = frozenset("""
    add all alter analyse analyze and any array as asc asymmetric authorization before
    between binary both by call cascade case cast change character check collate column
    condition constraint convert create cross cube cume_dist current_catalog current_date
    current_role current_schema current_time current_timestamp current_user cursor
    database databases day_hour dec decimal declare default deferrable delete dense_rank
    desc describe distinct div do double drop each else empty end enclosed escaped except
    exists exit explain false fetch first_value float for force foreign from full fulltext
    function generated get glob grant group grouping groups having if ignore ilike in index
    infile initially inner inout insert int integer intersect interval into is isnull join
    json_table key keys kill lag last_value lateral lead leading leave left like limit
    linear lines load localtime localtimestamp lock long loop manual match maxvalue mod
    modifies natural not notnull nth_value ntile null numeric of offset on only optimize
    option optionally or order out outer over overlaps partition percent_rank placing
    precision primary procedure purge range rank read reads real recursive references regexp
    release rename repeat replace require resignal restrict return returning revoke right
    rlike row row_number rows schema schemas select separator session_user set show signal
    similar smallint some spatial specific sql ssl starting stored symmetric system table
    tablesample terminated then to trailing transaction trigger true undo union unique
    unlock unsigned update usage use user using values varchar variadic varying verbose
    virtual when where while window with write xor
""".split())

_DATE_BUCKETS = {
    "year": ("YYYY", "%Y"),
    "month": ("YYYY-MM", "%Y-%m"),
    "day": ("YYYY-MM-DD", "%Y-%m-%d"),
    "hour": ("YYYY-MM-DD HH24:00", "%Y-%m-%d %H:00"),
}

_FLIPPED = {JoinType.LEFT: JoinType.RIGHT, JoinType.RIGHT: JoinType.LEFT}


class IntentRenderError(IntentError, ValueError):
    """Raised when a QueryIntent cannot be safely rendered to SQL."""


@dataclass(frozen=True)
class RenderedSQL:
    """A parameterized statement: SQL text with placeholders + ordered params."""

    sql: str
    params: tuple[Any, ...] = ()


def render_sql(
    intent: QueryIntent, *, dialect: str, known_names: Collection[str] = ()
) -> RenderedSQL:
    """Render a QueryIntent to a single parameterized SQL statement.

    Args:
        intent: the query intent to render.
        dialect: target engine — ``sqlite`` (``?``) or ``postgres``/``mysql`` (``%s``).
        known_names: table and column names read from the database. They may contain
            spaces, dashes or non-ASCII letters; any other name must be a plain
            identifier.
    """
    if dialect not in _PLACEHOLDER:
        raise IntentRenderError(f"Unsupported dialect: {dialect!r}")

    type_name = _type_name(intent.query_type)
    if type_name in _DDL_FORBIDDEN:
        raise IntentRenderError(f"DDL/forbidden query type not allowed: {type_name}")
    if type_name not in _ALLOWED_QUERY_TYPES:
        raise IntentRenderError(f"Query type not supported by intent renderer: {type_name}")

    renderer = _Renderer(intent, type_name, dialect, frozenset(known_names))
    sql = renderer.insert() if type_name == "INSERT" else renderer.select()
    return RenderedSQL(sql=sql, params=tuple(renderer.params))


def _type_name(query_type: Any) -> str:
    if hasattr(query_type, "name"):
        return str(query_type.name).upper()
    return str(query_type).upper()


class _Renderer:
    def __init__(
        self, intent: QueryIntent, type_name: str, dialect: str, known_names: frozenset[str]
    ):
        self.intent = intent
        self.type_name = type_name
        self.dialect = dialect
        self.known_names = known_names
        self.ph = _PLACEHOLDER[dialect]
        self.params: list[Any] = []

    # -- identifiers ----------------------------------------------------------

    def _ident(self, raw: Any) -> str:
        """Validate and quote a name (optionally dotted, ``*`` allowed), or fail closed."""
        text = str(raw).strip()
        if text in self.known_names and not _UNSAFE_IDENT_RE.search(text):
            return self._quote(text)
        if not text:
            raise IntentRenderError("Empty identifier")
        parts = text.split(".")
        rendered = []
        for i, part in enumerate(parts):
            if part == "*" and i == len(parts) - 1:
                rendered.append("*")
            elif _IDENT_RE.fullmatch(part) or (
                part in self.known_names and not _UNSAFE_IDENT_RE.search(part)
            ):
                rendered.append(self._quote(part))
            else:
                raise IntentRenderError(f"Invalid identifier: {raw!r}")
        return ".".join(rendered)

    def _quote(self, name: str) -> str:
        plain = _PLAIN_RE if self.dialect == "postgres" else _IDENT_RE
        if plain.fullmatch(name) and name.lower() not in _RESERVED:
            return name
        q = _QUOTE[self.dialect]
        return f"{q}{name}{q}"

    def _column(self, col: Column) -> str:
        if col.times is not None:
            if col.bucket or col.times.bucket or col.times.times or "*" in (
                col.name, col.times.name
            ):
                raise IntentRenderError("Only two plain columns can be multiplied")
            return f"({self._column(replace(col, times=None))} * {self._column(col.times)})"
        text = f"{self._ident(col.table)}.{self._ident(col.name)}" if col.table else (
            self._ident(col.name)
        )
        if col.bucket is None:
            return text
        if col.bucket not in _DATE_BUCKETS:
            raise IntentRenderError(
                f"Unsupported date bucket {col.bucket!r}; use one of {sorted(_DATE_BUCKETS)}"
            )
        pg_format, strftime_format = _DATE_BUCKETS[col.bucket]
        if self.dialect == "postgres":
            return f"TO_CHAR({text}, '{pg_format}')"
        if self.dialect == "mysql":
            return f"DATE_FORMAT({text}, '{strftime_format}')"
        return f"STRFTIME('{strftime_format}', {text})"

    # -- SELECT ---------------------------------------------------------------

    def select(self) -> str:
        intent = self.intent
        distinct = (
            "DISTINCT "
            if self.type_name != "COUNT" and (intent.distinct or self.type_name == "DISTINCT")
            else ""
        )
        # Identifiers are validated by _ident() and every value is a bound parameter,
        # so this f-string interpolates only trusted structural tokens.
        parts = [f"SELECT {distinct}{self._projection()} FROM {self._from()}"]  # noqa: S608  # nosec B608

        where = self._group(intent.conditions)
        if where:
            parts.append(f"WHERE {where}")
        if intent.group_by:
            parts.append("GROUP BY " + ", ".join(self._column(c) for c in intent.group_by))
        having = self._group(intent.having, having=True)
        if having:
            parts.append(f"HAVING {having}")
        if intent.order_by:
            parts.append("ORDER BY " + ", ".join(
                f"{self._output_ref(ob.column)} {'ASC' if ob.ascending else 'DESC'}"
                for ob in intent.order_by
            ))
        parts.extend(self._limit())
        return " ".join(parts)

    def _limit(self) -> list[str]:
        limit = _non_negative_int(self.intent.limit, "limit")
        offset = _non_negative_int(self.intent.offset, "offset")
        parts = []
        if limit is not None:
            parts.append(f"LIMIT {limit}")
        elif offset and self.dialect == "sqlite":
            parts.append("LIMIT -1")
        elif offset and self.dialect == "mysql":
            parts.append("LIMIT 18446744073709551615")
        if offset:
            parts.append(f"OFFSET {offset}")
        return parts

    def _projection(self) -> str:
        intent = self.intent
        if self.type_name == "COUNT" and not intent.aggregations:
            return self._count_projection()

        grouped = {_key(c) for c in intent.group_by}
        aggregated = {a.column.name.lower() for a in intent.aggregations}
        columns = [
            c for c in intent.columns
            # Models list the aggregated column as well; selecting it next to its own
            # SUM() is an error in Postgres and a random row's value elsewhere.
            if not (intent.aggregations and _key(c) not in grouped
                    and (c.name == "*" or c.name.lower() in aggregated))
        ]
        items = self._labelled(columns)
        items.extend(self._aggregation(a) for a in intent.aggregations)
        return ", ".join(items) if items else "*"

    def _labelled(self, columns: list[Column]) -> list[str]:
        """Render projected columns, naming those whose name would be lost or repeated."""
        names = [(c.alias or c.name).lower() for c in columns if not (c.bucket or c.times)]
        items = []
        for col in columns:
            expr = self._column(col)
            alias = col.alias
            if alias is None and col.times:
                alias = f"{col.name}_x_{col.times.name}"
            elif alias is None and col.bucket:
                alias = f"{col.name}_{col.bucket}"
            elif alias is None and col.table and names.count(col.name.lower()) > 1:
                # Rows are dicts: two columns called `id` would overwrite each other.
                alias = f"{col.table.rsplit('.', 1)[-1]}_{col.name}"
            if alias and alias != col.alias and not _IDENT_RE.fullmatch(alias):
                alias = None
            items.append(f"{expr} AS {self._alias(alias)}" if alias else expr)
        return items

    def _count_projection(self) -> str:
        intent = self.intent
        grouped = {_key(c) for c in intent.group_by}
        labels = [c for c in intent.columns if _key(c) in grouped]
        counted = [c for c in intent.columns if _key(c) not in grouped]
        if intent.distinct and len(counted) > 1:
            raise IntentRenderError("COUNT with distinct supports exactly one column")
        if len(counted) == 1 and counted[0].name != "*":
            distinct = "DISTINCT " if intent.distinct else ""
            count = f"COUNT({distinct}{self._column(counted[0])})"
        else:
            count = "COUNT(*)"
        return ", ".join([*self._labelled(labels), f"{count} AS count"])

    def _alias(self, alias: str) -> str:
        if not _IDENT_RE.fullmatch(alias):
            raise IntentRenderError(f"Invalid alias: {alias!r}")
        return self._quote(alias)

    def _aggregation(self, agg: Aggregation) -> str:
        expr = self._aggregate_expr(agg)
        return f"{expr} AS {self._alias(agg.alias)}" if agg.alias else expr

    def _aggregate_expr(self, agg: Aggregation) -> str:
        column = self._column(agg.column)
        if column.endswith("*") and agg.function != AggregateFunction.COUNT:
            raise IntentRenderError(f"{agg.function.value} needs a column, not *")
        if column.endswith("*"):
            if agg.distinct:
                raise IntentRenderError("COUNT(DISTINCT *) is not valid SQL; name a column")
            return "COUNT(*)"
        distinct = "DISTINCT " if agg.distinct else ""
        if agg.function == AggregateFunction.GROUP_CONCAT and self.dialect == "postgres":
            return f"STRING_AGG({distinct}CAST({column} AS TEXT), ',')"
        return f"{agg.function.value}({distinct}{column})"

    def _output_ref(self, col: Column, *, having: bool = False) -> str:
        """A name in ORDER BY/HAVING: an output alias, an aggregate call, or a column."""
        if not col.table and col.times is None:
            for agg in self.intent.aggregations:
                if agg.alias and agg.alias.lower() == col.name.lower():
                    # Postgres does not accept output aliases in HAVING.
                    return self._aggregate_expr(agg) if having else self._alias(agg.alias)
            call = AGGREGATE_CALL_RE.fullmatch(col.name)
            if call:
                function, distinct, name = call.groups()
                table, _, column = name.rpartition(".")
                return self._aggregate_expr(Aggregation(
                    AggregateFunction(function.upper()),
                    Column(column, table or None),
                    distinct=bool(distinct),
                ))
        return self._column(col)

    # -- FROM / JOIN ----------------------------------------------------------

    def _from(self) -> str:
        """Order tables so each join attaches one new table to those already placed.

        Models usually list every table in ``tables`` *and* describe the joins, in any
        order, so the joined tables must not be repeated in FROM.
        """
        intent = self.intent
        joins = list(intent.joins)
        for join in joins:
            if join.left_table == join.right_table:
                raise IntentRenderError(f"Self-joins are not supported: {join.left_table}")
        if not joins:
            return ", ".join(self._ident(t) for t in dict.fromkeys(intent.tables))

        joined = {j.right_table for j in joins}
        linked = joined | {j.left_table for j in joins}
        roots = [t for t in dict.fromkeys(intent.tables) if t not in joined]
        if not any(t in linked for t in roots):
            roots.append(next((j.left_table for j in joins if j.left_table not in joined),
                              joins[0].left_table))
        placed = set(roots)
        # Not a comma: it binds looser than JOIN, hiding earlier tables from ON.
        clauses = [" CROSS JOIN ".join(self._ident(t) for t in roots)]
        conditions: dict[str, tuple[JoinType, int]] = {}

        while joins:
            reachable = [j for j in joins if {j.left_table, j.right_table} & placed]
            if not reachable:
                names = ", ".join(sorted({joins[0].left_table, joins[0].right_table}))
                raise IntentRenderError(f"Join is not connected to the other tables: {names}")
            join = reachable[0]
            joins.remove(join)
            on = (
                f"{self._ident(join.left_table)}.{self._ident(join.left_column)} = "
                f"{self._ident(join.right_table)}.{self._ident(join.right_column)}"
            )
            if {join.left_table, join.right_table} <= placed:
                self._extend_join(clauses, conditions, join, on)
                continue
            new, join_type = join.right_table, join.join_type
            if new in placed:
                new, join_type = join.left_table, _FLIPPED.get(join_type, join_type)
            if join_type == JoinType.FULL and self.dialect == "mysql":
                raise IntentRenderError("MySQL has no FULL JOIN; use LEFT or RIGHT")
            placed.add(new)
            conditions[new] = (join.join_type, len(clauses))
            clauses.append(f"{join_type.value} JOIN {self._ident(new)} ON {on}")
        return " ".join(clauses)

    @staticmethod
    def _extend_join(
        clauses: list[str],
        conditions: dict[str, tuple[JoinType, int]],
        join: JoinCondition,
        on: str,
    ) -> None:
        """Both tables are already joined: a composite key, so add to the later ON."""
        entries = [conditions[t] for t in (join.left_table, join.right_table) if t in conditions]
        join_type, index = max(entries, key=lambda e: e[1], default=(None, -1))
        if join_type != join.join_type:
            raise IntentRenderError(
                f"Conflicting joins between {join.left_table} and {join.right_table}"
            )
        clauses[index] += f" AND {on}"

    # -- conditions -----------------------------------------------------------

    def _group(self, group: ConditionGroup | None, *, having: bool = False) -> str:
        if group is None:
            return ""
        parts = []
        for item in group.conditions:
            if isinstance(item, ConditionGroup):
                nested = self._group(item, having=having)
                if nested:
                    parts.append(f"({nested})")
            else:
                parts.append(self._condition(item, having=having))
        return f" {group.operator.value} ".join(parts)

    def _bind(self, value: Any) -> str:
        if isinstance(value, (dict, list, tuple, set)):
            raise IntentRenderError("A condition value must be a single literal")
        self.params.append(value)
        return self.ph

    def _condition(self, cond: Condition, *, having: bool) -> str:
        col = self._output_ref(cond.column, having=True) if having else self._column(cond.column)
        op, value = cond.operator, cond.value

        if value is None and op in (ComparisonOperator.EQ, ComparisonOperator.NE):
            # `= NULL` is never true, so it would silently return nothing.
            op = (
                ComparisonOperator.IS_NULL
                if op == ComparisonOperator.EQ
                else ComparisonOperator.IS_NOT_NULL
            )
        if op == ComparisonOperator.IS_NULL:
            return f"{col} IS NULL"
        if op == ComparisonOperator.IS_NOT_NULL:
            return f"{col} IS NOT NULL"
        if op in (ComparisonOperator.IN, ComparisonOperator.NOT_IN):
            values = list(value)
            if not values:
                return "1 = 0" if op == ComparisonOperator.IN else "1 = 1"
            return f"{col} {op.value} ({', '.join(self._bind(v) for v in values)})"
        if value is None:
            raise IntentRenderError(f"{op.value} needs a value")
        if op == ComparisonOperator.BETWEEN:
            low, high = value
            return f"{col} BETWEEN {self._bind(low)} AND {self._bind(high)}"
        if op == ComparisonOperator.ILIKE:
            # LIKE already ignores ASCII case in SQLite and MySQL's default collations.
            return f"{col} {'ILIKE' if self.dialect == 'postgres' else 'LIKE'} {self._bind(value)}"
        return f"{col} {op.value} {self._bind(value)}"

    # -- INSERT ---------------------------------------------------------------

    def insert(self) -> str:
        intent = self.intent
        if len(intent.tables) != 1:
            raise IntentRenderError("INSERT intent requires exactly one table")
        names = [c.name for c in intent.columns if c.name != "*"]
        if not names:
            raise IntentRenderError("INSERT intent requires explicit columns")
        values = intent.values
        if isinstance(values, dict):
            if set(values) != set(names):
                raise IntentRenderError("INSERT values must match the listed columns")
            ordered = [values[n] for n in names]
        elif isinstance(values, (list, tuple)):
            if len(values) != len(names):
                raise IntentRenderError("INSERT values length must match columns")
            ordered = list(values)
        else:
            raise IntentRenderError("INSERT values must be a dict or sequence")

        table = self._ident(intent.tables[0])
        columns = ", ".join(self._ident(n) for n in names)
        markers = ", ".join(self._bind(v) for v in ordered)
        # Names are validated by _ident() and every value is bound.
        return f"INSERT INTO {table} ({columns}) VALUES ({markers})"  # noqa: S608  # nosec B608


def _key(col: Column) -> tuple[str, str | None, str | None]:
    return col.name.lower(), col.bucket, str(col.times).lower() if col.times else None


def _non_negative_int(value: Any, label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise IntentRenderError(f"{label} must be a non-negative integer, got {value!r}")
    return value
