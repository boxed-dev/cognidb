"""Dialect-aware SQL security guard built on a real AST (sqlglot).

This is the single source of parsing truth for CogniDB. It replaces the previous
regex + sqlparse-tokenizer checks, which the audit showed were bypassable by
tautologies, ``UNION ALL``, data-modifying CTEs, comma-joins, schema-qualified
and bracket-quoted identifiers.

Design: parse once with the target dialect; **fail closed** on any parse error;
gate on the *structure* of the statement, never on its text. Because sqlglot has
already resolved the grammar, a ``DELETE`` hidden in a CTE or a comment cannot
hide from ``find_all(exp.Delete)``.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError
from sqlglot.tokens import TokenType

from ..core.exceptions import SecurityError


class GuardError(SecurityError):
    """Raised when a statement violates the security guard."""


# Dialect names understood by sqlglot for the engines CogniDB supports.
_DIALECTS = {"sqlite", "postgres", "mysql"}

# Write nodes — used both to name the operation and to detect hidden writes.
_WRITE_NODES: tuple[type, ...] = (exp.Insert, exp.Update, exp.Delete, exp.Merge)

# Structurally dangerous nodes that may never appear anywhere in a statement,
# in any mode (DDL + admin). Built with getattr so a sqlglot version that lacks
# one of these classes does not break import.
_DANGEROUS_NAMES = (
    "Create", "Drop", "Alter", "TruncateTable", "Command",
    "Pragma", "Attach", "Detach", "Copy", "Grant",
)
_DANGEROUS: tuple[type, ...] = tuple(
    getattr(exp, name) for name in _DANGEROUS_NAMES if hasattr(exp, name)
)

# Functions that read files, execute code, reach other servers, run SQL held in a
# string (which would hide its tables from the ACL), change server state, or burn
# time. Matched against the function name in the parsed AST, so casing, comments,
# quoting and schema qualification cannot obfuscate them. Defense-in-depth on top
# of a least-privilege read-only DB role.
_DANGEROUS_FUNC_RE = re.compile(
    r"""^(?:
      load_file | load_data | readfile | writefile | load_extension | fts3_tokenizer
    | pg_read_\w+ | pg_write_\w+ | pg_ls_\w+ | pg_stat_file | pg_file_\w+ | pg_logdir_ls
    | lo_\w+ | loread | lowrite
    | dblink\w* | postgres_fdw_\w+
    | (?:query|table|schema|database|cursor)_to_xml\w* | ts_stat | crosstab\w* | connectby
    | set_config | setval
    | sleep | pg_sleep\w* | benchmark | waitfor
    | get_lock | release_lock | release_all_locks | pg_(?:try_)?advisory_\w+
    | (?:master|source)_pos_wait | wait_for_executed_gtid_set
    | sys_exec | sys_eval | sys_get | sys_set | xp_\w+ | sp_\w+
    # Every other pg_* function administers or inspects the server.
    | pg_(?!typeof$|size_pretty$)\w+ | current_setting | pragma_\w+
    )$""",
    re.VERBOSE,
)

# Harmless functions sqlglot does not model as typed nodes. With access control on,
# any *other* unmodelled function is refused: a user-defined or extension function
# can read tables the AST never mentions.
_ACL_SAFE_FUNCS = frozenset("""
    abs acos age array_agg asin atan atan2 avg bool_and bool_or btrim cardinality
    ceil ceiling char char_length character_length chr coalesce concat concat_ws cos
    cot count cume_dist curdate current_date current_time current_timestamp curtime
    date date_add date_diff date_format date_part date_sub date_trunc datediff datetime
    day dayname dayofmonth dayofweek dayofyear degrees dense_rank div elt every exp
    field find_in_set first_value floor format from_days from_unixtime glob greatest
    group_concat hex hour if ifnull iif initcap instr isfinite isnull json_agg
    json_array json_array_length json_build_array json_build_object json_extract
    json_extract_path json_extract_path_text json_group_array json_group_object
    json_object json_object_agg json_type json_unquote json_valid jsonb_agg
    jsonb_array_length jsonb_build_object jsonb_extract_path jsonb_extract_path_text
    julianday justify_days justify_hours justify_interval lag last_day last_value lcase
    lead least left length like likely ln localtime localtimestamp locate log log10 log2
    lower lpad ltrim make_date make_interval make_time make_timestamp max md5 mid min
    minute mod mode month monthname nth_value ntile nullif now octet_length percent_rank
    percentile_cont percentile_disc period_add period_diff pi position pow power printf
    quarter quote radians random rank regexp_count regexp_like regexp_match
    regexp_matches regexp_replace regexp_split_to_array regexp_substr repeat replace
    reverse right round row_number rpad rtrim sec_to_time second sha1 sha2 sign sin
    soundex split_part sqrt std stddev stddev_pop stddev_samp str_to_date strftime
    string_agg string_to_array strpos substr substring substring_index sum tan time
    time_format time_to_sec timediff timestamp timestampadd timestampdiff to_ascii
    to_char to_date to_days to_hex to_number to_timestamp total translate trim trunc
    truncate typeof ucase unicode unhex unixepoch unix_timestamp unlikely upper
    utc_date utc_time utc_timestamp var_pop var_samp variance week weekday weekofyear
    width_bucket year yearweek
""".split())

# MySQL runs the body of /*! ... */ (MariaDB: /*M! ... */) even though every parser,
# sqlglot included, sees a comment; /*+ ... */ hints can lift execution limits.
_EXECUTABLE_COMMENT_RE = re.compile(r"/\*\s*(?:M?!|\+)", re.IGNORECASE)

# Text that engines and parsers disagree is a comment. Postgres nests /* */ and the
# others do not; MySQL only starts a -- comment before whitespace (`1--1` is 2). SQL
# hidden in that gap would run without having been checked, so it is refused.
_NESTED_COMMENT_RE = re.compile(r"/\*(?:(?!\*/).)*?/\*", re.DOTALL)
_MYSQL_DOUBLE_DASH_RE = re.compile(r"--(?![\s\x00-\x1f]|$)")

# Schemas holding password hashes, other sessions' queries and server settings. A
# question never needs them, and a powerful database role could read them all.
_SYSTEM_SCHEMAS = frozenset({
    "information_schema", "mysql", "performance_schema", "sys", "ndbinfo",
})
_SYSTEM_TABLE_PREFIXES = {
    "postgres": ("pg_",), "sqlite": ("sqlite_", "dbstat"), "mysql": (),
}

# Columns that exist without being declared, so no schema snapshot lists them.
_PSEUDO_COLUMNS = frozenset({
    "rowid", "oid", "_rowid_", "ctid", "xmin", "xmax", "cmin", "cmax", "tableoid",
})

# Base "query" type (Select/Union/Subquery/…). Present in modern sqlglot.
_QUERY = getattr(exp, "Query", None)


def _is_query(node: exp.Expression) -> bool:
    if _QUERY is not None:
        return isinstance(node, _QUERY)
    return isinstance(node, (exp.Select, exp.Union, exp.Subquery))


@dataclass(frozen=True)
class TableRef:
    """A base-table reference, spelled the way the engine resolves it.

    Unquoted names are lowercased. Names that stay case-sensitive in the engine
    (quoted Postgres identifiers, MySQL tables) keep their case, so ``"Users"``
    is never mistaken for ``users``.
    """

    name: str
    db: str = ""
    catalog: str = ""

    @property
    def key(self) -> str:
        # A dot *inside* a quoted name must not read as a schema separator.
        return ".".join(
            f'"{p}"' if "." in p else p for p in (self.catalog, self.db, self.name) if p
        )


@dataclass(frozen=True)
class GuardResult:
    operation: str
    tables: tuple[TableRef, ...]
    columns_by_table: dict[str, tuple[str, ...]]
    # What the statement does to each table: SELECT, or INSERT/UPDATE/DELETE for a target.
    operations_by_table: dict[str, frozenset[str]] = field(default_factory=dict)
    # Columns named as INSERT targets ("*" when the statement does not name any).
    insert_columns_by_table: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Functions the ACL cannot vouch for (see ``_ACL_SAFE_FUNCS``).
    unverified_functions: tuple[str, ...] = ()


def _operation_of(node: exp.Expression) -> str:
    if isinstance(node, exp.Insert):
        return "INSERT"
    if isinstance(node, exp.Update):
        return "UPDATE"
    if isinstance(node, exp.Delete):
        return "DELETE"
    if isinstance(node, exp.Merge):
        return "MERGE"
    if _is_query(node):
        return "SELECT"
    # Drop/Create/Alter/Truncate/Grant/Pragma/Attach/Copy/Command/Set/Use/…
    raise GuardError(f"Statement type {type(node).__name__} is not allowed")


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _fold(name: str) -> str:
    """ASCII-only lowercasing: the engines do not fold other letters."""
    return name.translate(_ASCII_LOWER)


def _ident(node: Any, dialect: str | None, *, table: bool = False) -> str:
    """Spell an identifier the way the engine resolves it (see ``TableRef``)."""
    if node is None:
        return ""
    name = node if isinstance(node, str) else node.name
    if dialect == "postgres" and isinstance(node, exp.Identifier) and node.args.get("quoted"):
        return name
    if dialect == "mysql" and table:
        return name
    return _fold(name)


def _is_select_scope(node: Any) -> bool:
    return isinstance(node, (exp.Select, exp.SetOperation))


def _is_scope(node: Any) -> bool:
    return _is_select_scope(node) or isinstance(node, _WRITE_NODES)


@dataclass
class _Sources:
    """What one SELECT/DML node reads from, excluding nested queries."""

    # (folded alias or name, base table key)
    tables: list[tuple[str, str]] = field(default_factory=list)
    # alias over a parenthesised join -> the base tables inside it
    groups: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    # aliases of subqueries, CTE references and table functions; their contents
    # are checked where they are written
    derived: set[str] = field(default_factory=set)
    has_derived: bool = False


class _Resolver:
    """Attributes every column reference to the base tables it could read.

    The rule throughout is *over-attribute when unsure*: a column that might come
    from two tables counts against both, and an unresolvable qualifier counts
    against every table in the statement. A mistake can then only cause a false
    denial, never a silent read.
    """

    def __init__(
        self,
        root: exp.Expression,
        dialect: str | None,
        schema: Mapping[str, Any] | None = None,
    ):
        self.root = root
        self.dialect = dialect
        self._sources: dict[int, _Sources] = {}
        self._targets = {id(t) for t in self._write_targets()}
        self._base = {
            id(t): ref
            for t in root.find_all(exp.Table)
            if (ref := self._table_ref(t)) is not None and not self._is_cte_ref(t)
        }
        self.tables = list({ref.key: ref for ref in self._base.values()}.values())
        self.all_keys = [t.key for t in self.tables]
        self._known_columns = self._schema_columns(schema)

    # -- tables ---------------------------------------------------------------

    def _write_targets(self) -> Iterator[exp.Table]:
        root = self.root
        if not isinstance(root, _WRITE_NODES):
            return
        target = root.this
        if isinstance(target, exp.Schema):
            target = target.this
        if isinstance(target, exp.Table):
            yield target
        # MySQL multi-table DELETE lists its targets separately.
        yield from (t for t in root.args.get("tables") or [] if isinstance(t, exp.Table))

    def _table_ref(self, tbl: exp.Table) -> TableRef | None:
        if not isinstance(tbl.this, exp.Identifier):
            return None  # a table function, judged by the function rules instead
        return TableRef(
            name=_ident(tbl.this, self.dialect, table=True),
            db=_ident(tbl.args.get("db"), self.dialect, table=True),
            catalog=_ident(tbl.args.get("catalog"), self.dialect, table=True),
        )

    def _cte_name(self, cte: exp.Expression) -> str:
        alias = cte.args.get("alias")
        return _ident(getattr(alias, "this", None), self.dialect, table=True)

    def _is_cte_ref(self, tbl: exp.Table) -> bool:
        """True only when a CTE of that name is certainly visible at ``tbl``.

        ``WITH secret AS (SELECT * FROM secret) ...`` reads the *physical* table
        inside the CTE body, and a DML target is always physical.
        """
        if tbl.args.get("db") or tbl.args.get("catalog") or id(tbl) in self._targets:
            return False
        name = _ident(tbl.this, self.dialect, table=True)
        child: Any = tbl
        node: Any = tbl.parent
        while node is not None:
            if isinstance(node, exp.With):
                for cte in node.expressions:
                    if cte is child:
                        if node.args.get("recursive") and self._cte_name(cte) == name:
                            return True
                        break
                    if self._cte_name(cte) == name:
                        return True
            else:
                for arg in ("with_", "with"):
                    with_ = node.args.get(arg)
                    if (
                        isinstance(with_, exp.With)
                        and with_ is not child
                        and any(self._cte_name(c) == name for c in with_.expressions)
                    ):
                        return True
            child, node = node, node.parent
        return False

    # -- scopes ---------------------------------------------------------------

    def _local_nodes(self, scope: exp.Expression) -> Iterator[exp.Expression]:
        """Descendants of ``scope`` that are not inside a nested query or CTE."""
        stack = [scope]
        while stack:
            for child in stack.pop().iter_expressions():
                if isinstance(child, exp.With):
                    continue
                yield child
                if not _is_select_scope(child):
                    stack.append(child)

    def _sources_of(self, scope: exp.Expression) -> _Sources:
        cached = self._sources.get(id(scope))
        if cached is not None:
            return cached
        src = _Sources()
        for node in self._local_nodes(scope):
            if isinstance(node, exp.Table):
                name = _fold(node.alias or node.name)
                ref = self._base.get(id(node))
                if ref is not None:
                    src.tables.append((name, ref.key))
                else:
                    src.derived.add(name)
                    src.has_derived = True
            elif isinstance(node, exp.Subquery):
                inner = node.this
                while isinstance(inner, exp.Subquery) and not inner.alias:
                    inner = inner.this
                if _is_select_scope(inner):
                    if node.alias or isinstance(node.parent, (exp.From, exp.Join)):
                        src.derived.add(_fold(node.alias))
                        src.has_derived = True
                elif node.alias:
                    keys = tuple(
                        self._base[id(t)].key
                        for t in node.find_all(exp.Table)
                        if id(t) in self._base
                    )
                    src.groups.append((_fold(node.alias), keys))
            elif isinstance(node, (exp.UDTF, exp.Lateral)):
                src.derived.add(_fold(node.alias))
                src.has_derived = True
        self._sources[id(scope)] = src
        return src

    def _scope_chain(self, node: exp.Expression) -> list[exp.Expression]:
        """Scopes whose sources ``node`` can name, innermost first.

        A CTE body or a plain FROM subquery cannot see its siblings, so the query
        that owns it is skipped; LATERAL ones can.
        """
        chain: list[exp.Expression] = []
        hidden = lateral = False
        child: Any = node
        parent: Any = node.parent
        while parent is not None:
            if isinstance(parent, exp.With):
                hidden = True
            elif isinstance(parent, exp.Lateral):
                lateral = True
            elif chain and not lateral and (
                isinstance(parent, exp.From)
                or (isinstance(parent, exp.Join) and child is parent.this)
                or (isinstance(parent, exp.Insert) and child is parent.args.get("expression"))
            ):
                hidden = True
            if _is_scope(parent):
                if not hidden:
                    chain.append(parent)
                hidden = lateral = False
            child, parent = parent, parent.parent
        return chain

    # -- columns --------------------------------------------------------------

    def _schema_columns(self, schema: Mapping[str, Any] | None) -> dict[str, frozenset[str]]:
        known: dict[str, frozenset[str]] = {}
        by_key = {_fold(t.key): t.key for t in self.tables}
        for table, columns in (schema or {}).items():
            key = by_key.get(_fold(str(table)))
            if key is None or not isinstance(columns, Mapping):
                continue
            nested = columns.get("columns")
            names = nested if isinstance(nested, Mapping) else columns
            if names:
                known[key] = known.get(key, frozenset()) | {_fold(str(c)) for c in names}
        return known

    def _owners(self, column: str, candidates: list[str], has_derived: bool) -> list[str]:
        """Narrow ``candidates`` to tables that can own ``column``, when provable."""
        name = _fold(column)
        if name in _PSEUDO_COLUMNS:
            return candidates
        unknown = [k for k in candidates if k not in self._known_columns]
        owners = [k for k in candidates if name in self._known_columns.get(k, ())]
        if owners:
            return owners + unknown
        if has_derived and not unknown:
            return []  # it can only be an output of a subquery checked elsewhere
        return candidates

    def columns_by_table(self) -> dict[str, tuple[str, ...]]:
        grouped: dict[str, set[str]] = {}

        def add(keys: Any, column: str) -> None:
            for key in keys:
                grouped.setdefault(key, set()).add(column)

        for node in self.root.walk():
            if isinstance(node, exp.Column):
                self._add_column(node, add)
            elif isinstance(node, exp.Star):
                if not isinstance(node.parent, (exp.Column, exp.Count)):
                    chain = self._scope_chain(node)
                    if chain:
                        src = self._sources_of(chain[0])
                        add([k for _, k in src.tables], "*")
                    else:
                        add(self.all_keys, "*")
            elif isinstance(node, exp.Join):
                self._add_join(node, add)
            elif isinstance(node, exp.Table) and id(node) in self._base:
                # `users AS u(a, b, c)` renames columns by position, so names used
                # against `u` say nothing about which columns are read.
                alias = node.args.get("alias")
                if (alias is not None and alias.args.get("columns")) or node.args.get("pivots"):
                    add([self._base[id(node)].key], "*")
        return {k: tuple(sorted(v)) for k, v in grouped.items()}

    def _add_join(self, join: exp.Join, add: Any) -> None:
        using = join.args.get("using") or []
        natural = str(join.args.get("method") or "").upper() == "NATURAL"
        if not using and not natural:
            return
        chain = self._scope_chain(join)
        keys = [k for _, k in self._sources_of(chain[0]).tables] if chain else self.all_keys
        if natural:
            add(keys, "*")  # compares every shared column without naming it
        for ident in using:
            name = _ident(ident if isinstance(ident, exp.Identifier) else ident.this, self.dialect)
            add(self._owners(name, keys, True), name)

    def _add_column(self, col: exp.Column, add: Any) -> None:
        name = "*" if isinstance(col.this, exp.Star) else _ident(col.this, self.dialect)
        if not name:
            return
        chain = self._scope_chain(col)
        sources = [self._sources_of(s) for s in chain]

        if col.table:
            qualifier = _fold(col.table)
            # Take matches from *every* visible scope, not just the nearest: SQLite
            # keeps looking outwards when the nearest match lacks the column.
            keys = [k for s in sources for alias, k in s.tables if alias == qualifier]
            groups = [g for s in sources for g in s.groups if g[0] == qualifier]
            for _, inner in groups:
                add(self._owners(name, list(inner), False) if name != "*" else inner, name)
            if keys:
                add(keys, name)
            elif not groups and not any(qualifier in s.derived for s in sources):
                add(self.all_keys, name)
            return

        if self._is_output_reference(col, name):
            return

        candidates = list(dict.fromkeys(k for s in sources for _, k in s.tables))
        has_derived = any(s.has_derived for s in sources)
        if candidates:
            add(self._owners(name, candidates, has_derived), name)
        elif not has_derived:
            add(self.all_keys, name)

        # Postgres: a bare table alias used as a value is the whole row
        # (`SELECT u FROM users u`, `row_to_json(u)`, `(u).ssn`).
        folded = _fold(name)
        for s in sources:
            add([k for alias, k in s.tables if alias == folded], "*")
            for alias, inner in s.groups:
                if alias == folded:
                    add(inner, "*")

    def _is_output_reference(self, col: exp.Column, name: str) -> bool:
        """``ORDER BY alias``: engines bind it to the SELECT output, not a column.

        Only a bare name directly under the query's own ORDER BY qualifies; inside
        an expression it means an input column again.
        """
        ordered = col.parent
        order = ordered.parent if isinstance(ordered, exp.Ordered) else None
        query = order.parent if isinstance(order, exp.Order) else None
        if isinstance(query, exp.SetOperation):
            while isinstance(query, (exp.SetOperation, exp.Subquery)):
                query = query.this
            if not isinstance(query, exp.Select):
                return False
            return any(_fold(e.alias_or_name) == _fold(name) for e in query.expressions)
        if not isinstance(query, exp.Select):
            return False
        return any(
            isinstance(e, exp.Alias) and _ident(e.args.get("alias"), self.dialect) == name
            for e in query.expressions
        )

    # -- writes ---------------------------------------------------------------

    def operations_by_table(self, operation: str) -> dict[str, frozenset[str]]:
        # With an explicit MySQL target list, the first FROM table is only read.
        listed = {id(t) for t in self.root.args.get("tables") or []}
        written = listed or self._targets
        ops: dict[str, set[str]] = {}
        for node_id, ref in self._base.items():
            ops.setdefault(ref.key, set()).add(operation if node_id in written else "SELECT")
        return {k: frozenset(v) for k, v in ops.items()}

    def insert_columns(self) -> dict[str, tuple[str, ...]]:
        if not isinstance(self.root, exp.Insert):
            return {}
        target = self.root.this
        names: tuple[str, ...] = ("*",)
        if isinstance(target, exp.Schema):
            names = tuple(sorted({_ident(e, self.dialect) for e in target.expressions})) or names
            target = target.this
        ref = self._base.get(id(target))
        return {ref.key: names} if ref else {}


def _parse(sql: str, dialect):
    """Parse to a list of statements or raise GuardError (fail closed)."""
    if _EXECUTABLE_COMMENT_RE.search(sql):
        raise GuardError("Executable comments and optimizer hints are not allowed")
    if _NESTED_COMMENT_RE.search(sql) or (
        dialect in ("mysql", None) and _MYSQL_DOUBLE_DASH_RE.search(sql)
    ):
        raise GuardError("Ambiguous comment is not allowed")
    if dialect is not None and dialect not in _DIALECTS:
        raise GuardError(f"Unsupported dialect: {dialect!r}")
    try:
        parsed = sqlglot.parse(sql, read=dialect)
    except ParseError as e:
        # Not str(e): that adds terminal colour codes and a copy of the statement.
        reason = e.errors[0].get("description") if e.errors else "syntax error"
        raise GuardError(f"Unparseable SQL rejected: {reason}") from e
    except Exception as e:  # tokenizer/other sqlglot errors — fail closed
        raise GuardError(f"SQL could not be parsed safely: {e}") from e
    statements = [s for s in parsed if s is not None]
    if not statements:
        raise GuardError("Empty statement is not allowed")
    return statements


def _refuse_system_tables(
    tables: list[TableRef], dialect: str | None, schema: Mapping[str, Any] | None
) -> None:
    prefixes = _SYSTEM_TABLE_PREFIXES.get(dialect or "", ("pg_", "sqlite_", "dbstat"))
    known = {_fold(str(t)) for t in schema or {}}
    for table in tables:
        name, db = _fold(table.name), _fold(table.db)
        if db in _SYSTEM_SCHEMAS or db.startswith("pg_") or (
            # An application table may be called pg_notes; then the schema lists it.
            name.startswith(prefixes) and not (name in known and not db)
        ):
            raise GuardError("System tables are not allowed")


def _function_names(node: exp.Expression) -> Iterator[tuple[str, bool]]:
    """Yield ``(lowercased name, modelled by sqlglot)`` for every function call."""
    for fn in node.find_all(exp.Func):
        if isinstance(fn, (exp.Anonymous, exp.AnonymousAggFunc)):
            yield str(fn.name).lower(), False
        else:
            for name in fn.sql_names():
                yield name.lower(), True


def _analyze_one(
    node: exp.Expression,
    allowed_operations: frozenset[str],
    dialect: str | None = None,
    schema: Mapping[str, Any] | None = None,
) -> GuardResult:
    operation = _operation_of(node)

    # SELECT ... INTO creates a table (Postgres) — it is a write, not a read.
    if node.find(exp.Into) is not None:
        raise GuardError("SELECT ... INTO is not allowed (it creates a table)")

    # DDL / admin may never appear anywhere in the tree.
    if list(node.find_all(*_DANGEROUS)):
        raise GuardError("DDL or administrative statements are not allowed")

    unverified: set[str] = set()
    for name, modelled in _function_names(node):
        if _DANGEROUS_FUNC_RE.match(name):
            raise GuardError(f"Disallowed function is not permitted: {name}")
        if name == "nextval" and operation == "SELECT":
            raise GuardError("Disallowed function is not permitted: nextval")
        if not modelled and name not in _ACL_SAFE_FUNCS:
            unverified.add(name)

    if operation == "SELECT" and "INSERT" not in allowed_operations and node.find(exp.Lock):
        raise GuardError("Locking reads (FOR UPDATE/SHARE) are not allowed in read mode")

    # Hidden writes: a read query must contain no write nodes (data-modifying CTE);
    # a write statement must contain exactly one write node (its own root).
    writes: list[exp.Expression] = list(node.find_all(*_WRITE_NODES))
    if operation == "SELECT":
        if writes:
            raise GuardError("Data-modifying statement is not allowed in a read query")
    elif len(writes) > 1:
        raise GuardError("Nested data-modifying statement is not allowed")

    if operation not in allowed_operations:
        raise GuardError(f"Operation {operation} is not allowed")

    if node.find(exp.SessionParameter):
        raise GuardError("Server variables are not allowed")

    resolver = _Resolver(node, dialect, schema)
    _refuse_system_tables(resolver.tables, dialect, schema)
    return GuardResult(
        operation=operation,
        tables=tuple(resolver.tables),
        columns_by_table=resolver.columns_by_table(),
        operations_by_table=resolver.operations_by_table(operation),
        insert_columns_by_table=resolver.insert_columns(),
        unverified_functions=tuple(sorted(unverified)),
    )


def analyze(
    sql: str,
    *,
    dialect: str | None,
    allowed_operations: frozenset[str],
    allow_multi_statement: bool = False,
    schema: Mapping[str, Any] | None = None,
) -> GuardResult:
    """Parse and security-gate a SQL string. Raises :class:`GuardError` on any violation.

    Args:
        sql: the SQL to check (the exact string that will execute).
        dialect: target engine — one of ``sqlite``/``postgres``/``mysql``, or
            ``None`` to parse with sqlglot's generic dialect.
        allowed_operations: the operations permitted by the active policy.
        allow_multi_statement: permit multiple statements (write mode opt-in only).
        schema: optional ``{table: {column: type}}``. Used only to pin an unqualified
            column to the tables that have it; without it such a column counts
            against every table in scope.
    """
    statements = _parse(sql, dialect)

    try:
        if len(statements) > 1:
            if not allow_multi_statement:
                raise GuardError("Multiple statements are not allowed")
            return _merge([
                _analyze_one(s, allowed_operations, dialect, schema) for s in statements
            ])

        return _analyze_one(statements[0], allowed_operations, dialect, schema)
    except GuardError:
        raise
    except Exception as e:  # never leak an unexpected error — fail closed
        raise GuardError(f"SQL rejected (analysis error): {e}") from e


def _merge(results: list[GuardResult]) -> GuardResult:
    tables: dict[str, TableRef] = {}
    columns: dict[str, set[str]] = {}
    inserts: dict[str, set[str]] = {}
    operations: dict[str, frozenset[str]] = {}
    functions: set[str] = set()
    for r in results:
        for t in r.tables:
            tables.setdefault(t.key, t)
        for key, cols in r.columns_by_table.items():
            columns.setdefault(key, set()).update(cols)
        for key, cols in r.insert_columns_by_table.items():
            inserts.setdefault(key, set()).update(cols)
        for key, ops in r.operations_by_table.items():
            operations[key] = operations.get(key, frozenset()) | ops
        functions.update(r.unverified_functions)
    return GuardResult(
        operation="MULTI",
        tables=tuple(tables.values()),
        columns_by_table={k: tuple(sorted(v)) for k, v in columns.items()},
        operations_by_table=operations,
        insert_columns_by_table={k: tuple(sorted(v)) for k, v in inserts.items()},
        unverified_functions=tuple(sorted(functions)),
    )


def split_statements(sql: str, dialect: str | None = None) -> list[str]:
    """Split a batch into statements, slicing the original text at real semicolons.

    Uses the dialect tokenizer, so a semicolon inside a literal does not split.
    """
    parts: list[str] = []
    start = 0
    for token in sqlglot.tokenize(sql, read=dialect):
        if token.token_type is TokenType.SEMICOLON:
            parts.append(sql[start : token.start].strip())
            start = token.end + 1
    parts.append(sql[start:].strip())
    return [p for p in parts if p]


def extract_table_refs(sql: str, dialect=None) -> tuple[TableRef, ...]:
    """Best-effort base-table extraction WITHOUT security gating (compat helper).

    Fails closed on unparseable SQL. Used by the legacy extractor shims.
    """
    refs: list[TableRef] = []
    seen = set()
    try:
        for stmt in _parse(sql, dialect):
            for t in _Resolver(stmt, dialect).tables:
                if t.key not in seen:
                    seen.add(t.key)
                    refs.append(t)
    except GuardError:
        raise
    except Exception as e:  # fail closed
        raise GuardError(f"table extraction failed: {e}") from e
    return tuple(refs)


def primary_operation(sql: str, dialect=None) -> str:
    """Return the primary operation keyword of the first statement (compat helper).

    Fails closed on unparseable SQL. Returns SELECT/INSERT/UPDATE/DELETE/MERGE for
    those, or the node type name uppercased (e.g. DROP, COMMAND) for anything else.
    """
    node = _parse(sql, dialect)[0]
    if isinstance(node, exp.Insert):
        return "INSERT"
    if isinstance(node, exp.Update):
        return "UPDATE"
    if isinstance(node, exp.Delete):
        return "DELETE"
    if isinstance(node, exp.Merge):
        return "MERGE"
    if _is_query(node):
        return "SELECT"
    return type(node).__name__.upper()
