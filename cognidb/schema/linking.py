"""Schema linking — select relevant tables for generation (ADR 0007)."""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any


def link_schema(
    natural_language: str,
    full_schema: dict[str, Any],
    *,
    top_k: int = 8,
    max_tables: int = 40,
    enable: bool = True,
) -> tuple[dict[str, Any], str]:
    """
    Return (schema_context, strategy) where strategy is
    'linked' | 'full' | 'full_truncated' | 'empty'.
    """
    if not full_schema:
        return {}, "empty"

    table_names = list(full_schema.keys())
    if not enable:
        return _bounded(full_schema, max_tables)

    if len(full_schema) <= min(top_k, max_tables):
        # Everything fits: a guess could only drop a table the question needs
        # (e.g. "revenue by country" names neither `orders` nor `customers`).
        return dict(full_schema), "full"

    tokens = {_singular(t) for t in re.findall(r"\w+", natural_language.lower())}
    scored = [
        (score, name)
        for name, score in zip(table_names, _scores(tokens, full_schema), strict=True)
        if score
    ]

    scored.sort(key=lambda x: (-x[0], x[1]))
    if not scored:
        return _bounded(full_schema, max_tables)

    limit = min(top_k, max_tables)
    chosen = [name for _, name in scored[:limit]]
    # Fill the remaining room with tables one foreign key away, so joins are possible.
    for name in list(chosen):
        for other in _neighbours(name, full_schema):
            if len(chosen) >= limit:
                break
            if other not in chosen:
                chosen.append(other)
    return {n: full_schema[n] for n in chosen}, "linked"


def _scores(tokens: set[str], schema: dict[str, Any]) -> list[int]:
    """How relevant each table is: name matches weigh most, then columns."""
    long_tokens = [t for t in tokens if len(t) > 2]
    scores = []
    for table, entry in schema.items():
        name, words, columns = _index(table, tuple(map(str, _columns(entry))))
        score = 10 if name in tokens else 0
        score += sum(3 for t in long_tokens if t in name or name in t)
        score += 2 * len(tokens & words)
        for column, parts in columns:
            if column in tokens:
                score += 2
            elif not tokens.isdisjoint(parts):
                score += 1
        scores.append(score)
    return scores


@lru_cache(maxsize=8192)
def _index(
    table: str, columns: tuple[str, ...]
) -> tuple[str, frozenset[str], tuple[tuple[str, frozenset[str]], ...]]:
    """A table's searchable words. Cached because schemas rarely change between questions."""
    name = _singular(table.lower())
    singular = [_singular(c.lower()) for c in columns]
    return (
        name,
        frozenset(_singular(w) for w in name.split("_")),
        tuple((c, frozenset(w for w in c.split("_") if len(w) > 2)) for c in singular),
    )


def _singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


def _columns(entry: Any) -> dict[str, Any]:
    if not isinstance(entry, dict):
        return {}
    return entry["columns"] if _is_nested_columns(entry) else entry


def _references(entry: Any) -> set[str]:
    """Tables a schema entry points at, from ``REFERENCES table(column)`` in its types."""
    return {
        m.group(1)
        for column_type in _columns(entry).values()
        if isinstance(column_type, str)
        and (m := re.search(r"REFERENCES ([^(]+)\(", column_type))
    }


def _neighbours(name: str, schema: dict[str, Any]) -> list[str]:
    outgoing = [t for t in schema if t in _references(schema[name])]
    incoming = [t for t in schema if name in _references(schema[t])]
    return outgoing + incoming


def _is_nested_columns(cols: dict) -> bool:
    return "columns" in cols and isinstance(cols.get("columns"), dict)


def _bounded(schema: dict[str, Any], max_tables: int) -> tuple[dict[str, Any], str]:
    keys = list(schema.keys())
    if len(keys) <= max_tables:
        return dict(schema), "full"
    truncated = {k: schema[k] for k in keys[:max_tables]}
    return truncated, "full_truncated"
