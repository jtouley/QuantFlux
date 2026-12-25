"""Typed reads of the publisher's text, and a list of what they could not read.

Ported from health-data-registry's staging.py. Every value is read with
TRY_CAST, so one bad cell never stops dbt with a bare cast error: the cell is
empty, the row is kept, and problem_select lists it (column, reason, value as
sent, file). transform_gen writes the typed reads into each staging model and
quality.py makes the list an error-severity check, so an unreadable value holds
LATEST instead of becoming an empty cell in a mart.
"""

from quantflux_research.contracts import Contract, Property

# Numbers as a publisher writes them. DuckDB's own casts also read 'nan', 'inf',
# '1e999' (as infinity) and '1_000', which no publisher means as a number, and
# round "1.5" to 2 as a whole number.
_NUMBER = "[-+]?([0-9]{1,30}([.][0-9]*)?|[.][0-9]+)([eE][-+]?[0-9]{1,2})?"
_WHOLE = "[-+]?[0-9]{1,30}([.]0*)?"
_ISO_DATE = "%Y-%m-%d"
# Text these types always read, asked first: a cast to DECIMAL is far slower.
_PLAIN = {
    "BIGINT": "[0-9]{1,18}",
    "DOUBLE": "[0-9]{1,18}([.][0-9]+)?",
    "DECIMAL(38, 6)": "[0-9]{1,18}([.][0-9]+)?",
}
# DuckDB reads text into a DECIMAL wider than 18 digits about 60 times slower than
# into DECIMAL(18, 6): 143 s against 2.5 s for 20 million 13F amounts, the same
# values. So plain amounts that fit the narrow type go through it.
_WIDE, _NARROW = "DECIMAL(38, 6)", "DECIMAL(18, 6)"
_FITS_NARROW = "[0-9]{1,12}([.][0-9]{1,6})?"
_EXPECTED = {
    "integer": "a whole number",
    "number": "a number",
    "date": "a date",
    "boolean": "a known flag",
    "timestamp": "a date and time",
}


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def typed(prop: Property) -> str:
    """The typed read of one publisher field, empty where the text does not fit."""
    raw = f"NULLIF(trim({quote(prop.name)}), '')"
    if prop.physicalType == "VARCHAR":
        return raw
    if prop.physicalType == "BOOLEAN":
        values = prop.custom("booleanValues") or {"true": ["true"], "false": ["false"]}
        true, false = (
            ", ".join(literal(v) for v in values[flag]) for flag in ("true", "false")
        )
        return (
            f"CASE WHEN {raw} IN ({true}) THEN true "
            f"WHEN {raw} IN ({false}) THEN false END"
        )
    if prop.physicalType == "DATE":
        layout = literal(prop.custom("dateFormat") or _ISO_DATE)
        return f"CAST(try_strptime({raw}, {layout}) AS DATE)"
    value = raw
    if prop.logicalType in ("integer", "number"):
        pattern = literal(_WHOLE if prop.logicalType == "integer" else _NUMBER)
        value = f"CASE WHEN regexp_full_match({raw}, {pattern}) THEN {raw} END"
    read = f"TRY_CAST({value} AS {prop.physicalType})"
    if prop.physicalType != _WIDE:
        return read
    return (
        f"CASE WHEN regexp_full_match({raw}, {literal(_FITS_NARROW)}) "
        f"THEN CAST(TRY_CAST({raw} AS {_NARROW}) AS {_WIDE}) ELSE {read} END"
    )


def _problem(prop: Property) -> tuple[str, str] | None:
    """The one way a column's value can be unreadable: (reason, condition)."""
    raw, empty = f"trim({quote(prop.name)})", f"({typed(prop)}) IS NULL"
    if prop.physicalType in _PLAIN:
        plain = literal(_PLAIN[prop.physicalType])
        empty = (
            f"CASE WHEN regexp_full_match({raw}, {plain}) THEN false ELSE {empty} END"
        )
    if prop.required:
        return (
            "a value is always expected here, and the publisher sent none that can be "
            "read",
            empty,
        )
    if prop.physicalType == "VARCHAR":
        return None
    said = f"the publisher sent something here that isn't {_EXPECTED[prop.logicalType]}"
    return said, f"{raw} <> '' AND {empty}"


def raw_relation(contract: Contract) -> str:
    """The publisher's text as the qf_raw plugin loaded it (dbt_raw)."""
    return f"raw.{quote(contract.id)}"


def problem_select(contract: Contract, tolerated: bool) -> str | None:
    """One row per value staging could not read, or None when none could be.

    `tolerated` picks the columns that declare tolerateUnreadable, or the rest.
    One scan of the raw table, whatever the number of columns.
    """
    cases, wheres = [], []
    for prop in contract.table.properties:
        found = _problem(prop)
        if found is None or bool(prop.custom("tolerateUnreadable")) != tolerated:
            continue
        reason, where = found
        wheres.append(f"({where})")
        cases.append(
            f"CASE WHEN {where} THEN struct_pack(column_name := {literal(prop.name)}, "
            f"reason := {literal(reason)}, value_as_sent := {quote(prop.name)}) END"
        )
    if not cases:
        return None
    listed = ",\n    ".join(cases)
    any_problem = "\n    OR ".join(wheres)
    return (
        "select unread.*, _raw_sha256, _period from (\n"
        f"  select unnest([\n    {listed}\n  ]) as unread, _raw_sha256, _period\n"
        f"  from {raw_relation(contract)}\n  where {any_problem}\n"
        ") where unread is not null"
    )
