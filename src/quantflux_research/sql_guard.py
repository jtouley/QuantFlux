"""The SQL a contract may carry: one read-only expression or SELECT on its columns.

Ported from health-data-registry's sql_guard.py, the part its contract rules
need: DuckDB's own parse of the text (json_serialize_sql) may hold only allowed
node types, the tables it is given, and functions on an allowlist, so a file, a
network read, a setting or a function this module has never heard of is refused.
DuckDB then runs it on empty tables of the declared columns, on a connection
that reaches no file, so a column the contract does not declare is refused too.
Left out: the registry's row limits, output sizes and sum rules, which guard SQL
a caller types. No caller types SQL here.

The generator runs this (transform_gen.generate), so quantflux-contracts, every
build and the test suite do; a server start does not.
"""

import json
from collections.abc import Callable, Iterator, Mapping
from typing import Any

import duckdb

from quantflux_research.contracts import Contract
from quantflux_research.quality import CALENDAR, TABLE, own_checks
from quantflux_research.staging import quote

META = {"_snapshot_id": "VARCHAR", "_raw_sha256": "VARCHAR", "_period": "VARCHAR"}
ROWS, SESSIONS = "contract_rows", "calendar_days"
# DuckDB's names. None reads a file, a URL, a setting, a variable or the catalog.
FUNCTIONS = frozenset(
    # aggregates and windows
    "count count_star count_if sum avg min max median mode quantile_cont "
    "quantile_disc stddev stddev_samp stddev_pop variance var_samp var_pop corr "
    "any_value arg_max arg_min first last bool_and bool_or string_agg row_number "
    "rank dense_rank percent_rank ntile lag lead first_value last_value "
    # numbers
    "abs ceil floor round trunc sqrt exp ln log2 log10 sign greatest least coalesce "
    "nullif isnan isinf isfinite pow power "
    # text
    "lower upper trim ltrim rtrim length substring replace concat left right "
    "split_part strpos lpad starts_with ends_with contains regexp_matches "
    "regexp_full_match regexp_extract regexp_replace "
    # dates and times
    "year quarter month week day dayofweek isodow dayofyear date_part date_trunc "
    "date_diff date_add date_sub strftime try_strptime make_date last_day "
    "to_timestamp timezone current_date to_years to_months to_days to_hours "
    "to_minutes to_seconds "
    # operators, which DuckDB parses as functions
    "+ - * / // % || ~~ !~~ ~~* !~~*".split()
)
# In a model these would give another table from the same rows on another day, or in
# another row order. A quality rule may still ask how old the data is.
UNSTABLE = frozenset("current_date any_value first last arg_max arg_min mode".split())
# DuckDB reads these, written with no brackets, as columns and only then as the clock.
CLOCK = frozenset(
    "current_date current_time current_timestamp localtime localtimestamp".split()
)
CLASSES = frozenset(
    "CONSTANT COLUMN_REF FUNCTION WINDOW SUBQUERY COMPARISON CONJUNCTION OPERATOR "
    "CASE CAST BETWEEN STAR TYPE".split()
)
TABLE_REFS = frozenset({"BASE_TABLE", "JOIN", "SUBQUERY", "EMPTY"})
NODES = frozenset({"SELECT_NODE", "SET_OPERATION_NODE"})


class ContractSqlRefused(ValueError):
    """A contract's SQL is not one read-only read of its own columns."""


def _tree(connection: duckdb.DuckDBPyConnection, sql: str) -> dict[str, Any]:
    """DuckDB's own parse of one SELECT."""
    row = connection.execute("SELECT json_serialize_sql(?)", [sql]).fetchone()
    parsed = json.loads(row[0]) if row else {"error": True}
    statements = parsed.get("statements") or []
    if parsed.get("error") or len(statements) != 1:
        raise ContractSqlRefused("it is not one SELECT or expression")
    return statements[0]["node"]


def _nodes(tree: Any) -> Iterator[dict[str, Any]]:
    stack = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            yield node
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def _function_refusal(node: dict[str, Any]) -> str | None:
    name = str(node["function_name"]).lower()
    # DuckDB itself writes a few built-ins, such as trim, as main.trim.
    elsewhere = node.get("catalog") or node.get("schema") not in ("", "main")
    if elsewhere or name not in FUNCTIONS:
        return f"{name} is not on the list of allowed functions"
    return None


def _refusal(node: dict[str, Any], tables: set[str]) -> str | None:
    kind, group = str(node.get("type")), node.get("class")
    sources = [node.get("from_table")]
    if kind == "JOIN":
        sources += [node["left"], node["right"]]
    if any(s is not None and s.get("type") not in TABLE_REFS for s in sources):
        return "it reads a table function"
    if kind.endswith("_NODE") and kind not in NODES:
        return f"{kind} is not allowed"
    if isinstance(group, str) and group not in CLASSES:
        return f"{group} is not allowed"
    if node.get("sample") is not None:
        return "a sample is not a repeatable read"
    qualified = node.get("schema_name") or node.get("catalog_name")
    if kind == "BASE_TABLE" and (qualified or node["table_name"].lower() not in tables):
        return f"it reads {node['table_name']}, not its own table"
    return _function_refusal(node) if group in ("FUNCTION", "WINDOW") else None


def _check(connection: duckdb.DuckDBPyConnection, sql: str, tables: set[str]) -> None:
    tree = _tree(connection, sql)
    parts = {
        str(entry["key"]).lower()
        for node in _nodes(tree)
        for entry in (node.get("cte_map") or {}).get("map", [])
    }
    for node in _nodes(tree):
        if refusal := _refusal(node, tables | parts):
            raise ContractSqlRefused(refusal)


def _run(connection: duckdb.DuckDBPyConnection, sql: str) -> tuple | None:
    """The SQL on empty tables: an undeclared column or a wrong type is refused."""
    try:
        return connection.execute(sql).fetchone()
    except duckdb.Error as exc:
        raise ContractSqlRefused(str(exc).splitlines()[0]) from exc


def _query(connection: duckdb.DuckDBPyConnection, query: str) -> None:
    sql = query.replace(TABLE, ROWS).replace(CALENDAR, SESSIONS)
    _check(connection, sql, {ROWS, SESSIONS})
    row = _run(connection, sql)
    if row is None or len(row) != 1 or row[0] is None:
        raise ContractSqlRefused(
            "it returns no number for a table with no rows, which would hold every "
            "build without them"
        )


def _expression(connection: duckdb.DuckDBPyConnection, text: str) -> None:
    # Alone, so it cannot close the brackets the generator writes round it; and in
    # brackets, so a comment cannot swallow what follows.
    alone = _tree(connection, f"select {text}")
    if len(alone.get("select_list") or []) != 1:
        raise ContractSqlRefused("it is not one expression")
    sql = f"select ({text}) from {ROWS} as src"
    _check(connection, sql, {ROWS})
    for node in _nodes(_tree(connection, sql)):
        name = str(node.get("function_name", "")).lower()
        column = [part.lower() for part in node.get("column_names") or []]
        if len(column) == 1 and column[0] in CLOCK:
            name = column[0]
        if name in UNSTABLE | CLOCK:
            raise ContractSqlRefused(f"{name} can differ between two builds")
    _run(connection, sql)


def _sandbox(columns: Mapping[str, str]) -> duckdb.DuckDBPyConnection:
    connection = duckdb.connect(":memory:")
    listed = ", ".join(f"{quote(name)} {kind}" for name, kind in columns.items())
    connection.execute(f"CREATE TABLE {ROWS} ({listed})")
    connection.execute(f"CREATE TABLE {SESSIONS} (day DATE)")
    connection.execute("SET enable_external_access = false")
    connection.execute("SET lock_configuration = true")
    return connection


def _columns(contract: Contract) -> dict[str, str]:
    own = {p.name: p.physicalType for p in contract.table.properties}
    return own | META if contract.kind_ == "raw" else own


Found = list[tuple[str, str, Callable[[duckdb.DuckDBPyConnection, str], None]]]


def _expressions(
    contract: Contract, source: Contract
) -> Iterator[tuple[dict[str, str], Found]]:
    """Each expression, with the columns it may read: the source's, then those this
    contract joins or derives higher in its list. DuckDB looks a name up in that order
    too, so a new column with a source column's name never stands in for it."""
    columns = _columns(source)
    for prop in contract.table.properties:
        text = prop.custom("expression")
        if text:
            yield columns, [(prop.name, text, _expression)]
        if text or prop.custom("from"):
            columns = {prop.name: prop.physicalType} | columns
    if contract.custom("filter"):
        yield _columns(source), [("filter", contract.custom("filter"), _expression)]


def guard(contract: Contract, source: Contract | None) -> None:
    """Refuse a contract whose SQL does more than read its own columns.

    `source` is the contract of the model a model contract is built from.
    """
    texts: Found = [(check.name, check.query, _query) for check in own_checks(contract)]
    parts = [(_columns(contract), texts)]
    if source is not None:
        parts += _expressions(contract, source)
    for columns, found in parts:
        if not found:
            continue
        with _sandbox(columns) as connection:
            for name, text, check in found:
                try:
                    if any(mark in text for mark in ("{{", "{%", "{#")):
                        raise ContractSqlRefused("dbt would read it as a template")
                    check(connection, text)
                except ContractSqlRefused as exc:
                    raise ContractSqlRefused(
                        f"{contract.id}.{name}: contract SQL is one read-only "
                        f"expression or SELECT over declared columns ({exc})"
                    ) from exc
