"""Check a QueryIntent against the real schema and spell its names correctly.

Models get names slightly wrong (case, a column on the wrong table, a table that
does not exist). Catching that here gives a precise, repairable error instead of a
generic database failure, and gives the renderer the exact spelling to quote.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from ..core.exceptions import IntentError
from ..core.query_intent import Column, Condition, ConditionGroup, QueryIntent, QueryType

# `SUM(total)` written where a column name belongs (ORDER BY / HAVING).
AGGREGATE_CALL_RE = re.compile(
    r"\s*(SUM|AVG|COUNT|MIN|MAX)\s*\(\s*(DISTINCT\s+)?([^()]+?)\s*\)\s*", re.IGNORECASE
)


def table_columns(entry: Any) -> Mapping[str, Any]:
    """Columns of a schema entry, for both ``{col: type}`` and ``{"columns": {...}}``."""
    if not isinstance(entry, Mapping):
        return {}
    nested = entry.get("columns")
    return nested if isinstance(nested, Mapping) else entry


def _lookup(name: str, names: Mapping[str, Any]) -> str | None:
    if name in names:
        return name
    matches = [n for n in names if n.lower() == name.lower()]
    return matches[0] if len(matches) == 1 else None


def resolve_intent(
    intent: QueryIntent,
    schema: Mapping[str, Any],
    *,
    visible: Mapping[str, Any] | None = None,
) -> QueryIntent:
    """Return a copy of ``intent`` whose names match ``schema`` exactly.

    Args:
        intent: the intent to check.
        schema: every table the connection can see. An empty schema skips the check.
        visible: the part of it the caller may read, used only to expand ``*``.

    Raises:
        IntentError: for a table or column that does not exist or is ambiguous.
    """
    if not schema:
        return intent
    return _IntentResolver(intent, schema, schema if visible is None else visible).resolve()


class _IntentResolver:
    def __init__(
        self, intent: QueryIntent, schema: Mapping[str, Any], visible: Mapping[str, Any]
    ):
        self.intent = intent
        self.schema = schema
        self.visible = visible
        self.tables = [self._table(t) for t in intent.tables]
        self.joins = [
            replace(j, left_table=self._table(j.left_table), right_table=self._table(j.right_table))
            for j in intent.joins
        ]
        used = self.tables + [t for j in self.joins for t in (j.left_table, j.right_table)]
        self.used = list(dict.fromkeys(used))
        self.outputs = {a.alias.lower() for a in intent.aggregations if a.alias} | {
            c.alias.lower() for c in intent.columns if c.alias
        }

    def resolve(self) -> QueryIntent:
        i = self.intent
        columns = [c for col in i.columns for c in self._projection(col)]
        values = i.values
        if i.query_type == QueryType.INSERT and isinstance(values, dict):
            values = {
                new.name: values[old.name]
                for old, new in zip(i.columns, columns, strict=True)
                if old.name in values
            }
        return replace(
            i,
            tables=self.tables,
            columns=columns,
            joins=[
                replace(
                    j,
                    left_column=self._column(Column(j.left_column, j.left_table)).name,
                    right_column=self._column(Column(j.right_column, j.right_table)).name,
                )
                for j in self.joins
            ],
            conditions=self._group(i.conditions),
            aggregations=[replace(a, column=self._column(a.column)) for a in i.aggregations],
            group_by=[self._column(c) for c in i.group_by],
            having=self._group(i.having, outputs=True),
            order_by=[
                replace(o, column=self._column(o.column, outputs=True)) for o in i.order_by
            ],
            values=values,
        )

    def _table(self, name: str) -> str:
        found = _lookup(name, self.schema)
        if found is not None:
            return found
        if "." in name:
            return name  # another schema: the database and the ACL decide
        raise IntentError(f"Unknown table: {name}")

    def _projection(self, col: Column) -> list[Column]:
        """Expand ``*`` when a plain star would lose or expose columns.

        Across a join, same-named columns would overwrite each other in the result
        rows; under a column allowlist, ``*`` would be refused outright.
        """
        if col.name != "*":
            return [self._column(col)]
        if self.intent.aggregations or self.intent.query_type == QueryType.COUNT:
            return [col]
        tables = [self._table(col.table)] if col.table else self.used
        restricted = any(
            len(table_columns(self.visible.get(t))) < len(table_columns(self.schema.get(t)))
            for t in tables
        )
        if not restricted and len(self.used) == 1:
            return [col]
        expanded = [
            Column(name, table if len(self.used) > 1 else None)
            for table in tables
            for name in table_columns(self.visible.get(table))
        ]
        return expanded or [col]

    def _column(self, col: Column, *, outputs: bool = False) -> Column:
        if col.times is not None:
            factor = self._column(col.times)
            return replace(self._column(replace(col, times=None)), times=factor)
        if col.name == "*" and not col.table:
            return col
        if col.table:
            table = self._table(col.table)
            if table not in self.used:
                raise IntentError(f"Column {col} uses table {table}, which is not in the query")
            known = table_columns(self.schema.get(table))
            if col.name == "*" or not known:
                return replace(col, table=table)
            name = _lookup(col.name, known)
            if name is None:
                raise IntentError(f"Unknown column: {table}.{col.name}")
            return replace(col, table=table, name=name)

        if outputs and (
            col.name.lower() in self.outputs or AGGREGATE_CALL_RE.fullmatch(col.name)
        ):
            return col
        if any(t not in self.schema for t in self.used):
            return col  # a table from another schema might own it
        owners = [
            (t, name)
            for t in self.used
            if (name := _lookup(col.name, table_columns(self.schema[t]))) is not None
        ]
        if not owners:
            raise IntentError(f"Unknown column: {col.name}")
        if len(owners) > 1 and not self._joined_on(col.name):
            choices = " or ".join(f"{t}.{n}" for t, n in owners)
            raise IntentError(f"Ambiguous column {col.name}: use {choices}")
        table, name = owners[0]
        return replace(col, name=name, table=table if len(owners) > 1 else None)

    def _joined_on(self, name: str) -> bool:
        """True when every join equates this column, so any owner gives the same value."""
        return bool(self.joins) and all(
            j.left_column.lower() == j.right_column.lower() == name.lower()
            and j.join_type.value == "INNER"
            for j in self.joins
        )

    def _group(
        self, group: ConditionGroup | None, *, outputs: bool = False
    ) -> ConditionGroup | None:
        if group is None:
            return None
        items: list[Condition | ConditionGroup] = []
        for item in group.conditions:
            if isinstance(item, ConditionGroup):
                nested = self._group(item, outputs=outputs)
                if nested is not None:
                    items.append(nested)
            else:
                items.append(replace(item, column=self._column(item.column, outputs=outputs)))
        return ConditionGroup(items, group.operator)
