"""Which rows of a mart changed between two builds, not only how many there are.

New days arrive with every build, so a total hides rows that went missing or were
given other values. Each mart's rows are matched by the key its contract declares,
and only the rows the old build already had are counted: gone, or changed.

Taken from coffee-data-tracker's release_changes model, which explains every past
row a release changes.
"""

import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import duckdb

from quantflux_research.contracts import load_contracts
from quantflux_research.release import MART_SCHEMA
from quantflux_research.staging import quote

# Two sums of the same numbers in another order may differ in the last digits.
TOLERANCE = 1e-9


def _columns(connection: duckdb.DuckDBPyConnection, side: str, table: str) -> dict:
    schema, name = table.split(".", 1)
    found = connection.execute(
        "SELECT column_name, data_type FROM duckdb_columns() "
        "WHERE database_name = ? AND schema_name = ? AND table_name = ?",
        [side, schema, name],
    ).fetchall()
    return dict(found)


def _differs(column: str, kind: str) -> str:
    a, b = f"a.{quote(column)}", f"b.{quote(column)}"
    if kind not in ("DOUBLE", "FLOAT"):
        return f"{a} IS DISTINCT FROM {b}"
    apart = f"abs({a} - {b}) > {TOLERANCE} * greatest(abs({a}), abs({b}))"
    return f"(({a} IS NULL) <> ({b} IS NULL) OR coalesce({apart}, false))"


def _past(
    connection: duckdb.DuckDBPyConnection, table: str, key: list[str]
) -> dict[str, int] | None:
    """The old build's rows that are gone or changed in the new one."""
    old, new = (_columns(connection, side, table) for side in ("a_db", "b_db"))
    if not key or not set(key) <= old.keys() & new.keys():
        return None
    shared = [c for c in old if c in new and c not in key and old[c] == new[c]]
    schema, name = map(quote, table.split(".", 1))
    changed = " OR ".join(_differs(c, old[c]) for c in shared) or "false"
    matched = " AND ".join(f"a.{quote(c)} = b.{quote(c)}" for c in key)
    absent = f"b.{quote(key[0])} IS NULL"
    row = connection.execute(
        f"SELECT count(*) FILTER (WHERE {absent}), "  # noqa: S608
        f"count(*) FILTER (WHERE NOT ({absent}) AND ({changed})) "
        f"FROM a_db.{schema}.{name} a LEFT JOIN b_db.{schema}.{name} b ON {matched}"
    ).fetchall()[0]
    return {"gone": row[0], "changed": row[1]}


def add(changes: Mapping[str, Any], old: Path, new: Path) -> None:
    """Give each mart that differs between the two warehouses its `past` counts."""
    marts = {MART_SCHEMA + c.model_name: c for c in load_contracts().values()}
    differing = [
        table
        for table, change in changes["tables"].items()
        if table.startswith(MART_SCHEMA)
        and "missing_from" not in change
        and not change["same"]
        and change["rows"]["old"]
    ]
    if not differing:
        return
    with tempfile.TemporaryDirectory(dir=new.parent) as spill, duckdb.connect() as con:
        con.execute(f"SET temp_directory = '{spill}'")
        con.execute("SET TimeZone = 'UTC'")
        for side, path in (("a_db", old), ("b_db", new)):
            con.execute(f"ATTACH '{path}' AS {side} (READ_ONLY)")
        for table in differing:
            contract = marts.get(table)
            past = contract and _past(con, table, [p.name for p in contract.key])
            if past:
                # A pooled row is meant to move as new events join it.
                past["pooled"] = bool(contract.custom("derivedOutput"))
                changes["tables"][table]["past"] = past
