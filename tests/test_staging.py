"""Staging reads what fits its type and lists what does not. Synthetic values only."""

import copy
from datetime import date, timedelta
from pathlib import Path

import duckdb
import pytest
import yaml
from price_fixtures import DAYS, NOW, bar, price_lake, save_day

from quantflux_research.build import BuildFailed, build, latest_build
from quantflux_research.contracts import Contract, Property
from quantflux_research.quality import checks
from quantflux_research.staging import problem_select, typed

CHECKOUT = Path(__file__).resolve().parents[1]
LOGICAL = {
    "VARCHAR": "string",
    "DATE": "date",
    "DOUBLE": "number",
    "BIGINT": "integer",
    "BOOLEAN": "boolean",
    "DECIMAL(38, 6)": "number",
}


def _property(kind: str, name: str = "x", required: bool = False, **custom) -> dict:
    return {
        "name": name,
        "physicalType": kind,
        "logicalType": LOGICAL[kind],
        "required": required,
        "description": "A field.",
        "customProperties": [{"property": "sourceField", "value": name.upper()}]
        + [{"property": k, "value": v} for k, v in custom.items()],
    }


def _read(kind: str, values: list[str | None], **custom) -> list:
    prop = Property.model_validate(_property(kind, **custom))
    with duckdb.connect() as connection:
        connection.execute("CREATE TABLE src (x VARCHAR)")
        connection.executemany("INSERT INTO src VALUES (?)", [[v] for v in values])
        rows = connection.execute(f"SELECT {typed(prop)} FROM src").fetchall()  # noqa: S608
    return [row[0] for row in rows]


# Typed reads -------------------------------------------------------------------


def test_the_publishers_layout_reads_as_a_date_and_empty_stays_empty() -> None:
    values = ["12/31/2025", " 06/30/2024 ", "", None]
    assert _read("DATE", values, dateFormat="%m/%d/%Y") == [
        date(2025, 12, 31),
        date(2024, 6, 30),
        None,
        None,
    ]


def test_a_date_in_another_layout_is_left_empty() -> None:
    assert _read("DATE", ["2025-12-31"], dateFormat="%m/%d/%Y") == [None]


def test_without_a_format_only_iso_dates_read() -> None:
    values = ["2025-12-31", "12/31/2025", "2025-12-31 junk", "2025-02-30"]
    assert _read("DATE", values) == [date(2025, 12, 31), None, None, None]


@pytest.mark.parametrize(
    ("kind", "layout"),
    [
        ("VARCHAR", "%m/%d/%Y"),
        ("DATE", "%m/%d"),
        ("DATE", "%Y%j"),
        ("DATE", "%Y'; DROP"),
        ("DATE", 2025),
    ],
)
def test_a_date_format_is_a_plain_layout_on_a_date_column(kind, layout) -> None:
    with pytest.raises(ValueError, match="dateFormat"):
        Property.model_validate(_property(kind, dateFormat=layout))


def test_numbers_are_plain_and_never_rounded() -> None:
    odd = ["nan", "inf", "1e999", "1_000", "1,000", "n/a", "0x10"]
    good = ["1.5", "-2", ".5", "3.", "1.2e3", " 7 "]
    assert _read("DOUBLE", good + odd) == [1.5, -2, 0.5, 3, 1200, 7, *[None] * 7]
    whole = ["12", "31.0", "-7", "1.5", "99999999999999999999", "1e3"]
    assert _read("BIGINT", whole) == [12, 31, -7, None, None, None]
    # More whole digits than the type holds: empty, not a cast error.
    assert _read("DECIMAL(38, 6)", ["9" * 33, "9" * 30 + "x"]) == [None, None]


def test_the_fast_read_of_a_wide_decimal_gives_the_value_a_plain_cast_gives() -> None:
    # Either side of what fits DECIMAL(18, 6), which reads far faster.
    edges = ["0", "007", "1.5", "999999999999.999999", "1000000000000"]
    edges += ["1234567890123.5", "1.1234567", "3.", ".5", "-2", "12345678901234567890"]
    with duckdb.connect() as connection:
        plain = connection.execute(
            "select list(CAST(v AS DECIMAL(38, 6))) from unnest(?) t(v)", [edges]
        ).fetchall()[0][0]
    assert _read("DECIMAL(38, 6)", edges) == plain


def test_an_unknown_flag_is_left_empty() -> None:
    flags = {"true": ["Y"], "false": ["N"]}
    assert _read("BOOLEAN", ["Y", "N", "", "maybe"], booleanValues=flags) == [
        True,
        False,
        None,
        None,
    ]


# The list of unreadable values ---------------------------------------------------


def _contract(**tolerated) -> Contract:
    path = CHECKOUT / "contracts" / "massive_splits.odcs.yaml"
    document = yaml.safe_load(path.read_text())
    table = document["schema"][0]
    table["quality"] = []
    table["properties"] = [
        _property("VARCHAR", "id", required=True) | {"primaryKey": True},
        _property("DOUBLE", "price", required=True),
        _property("BIGINT", "trades", **tolerated),
        _property("VARCHAR", "note"),
    ]
    table["properties"][0]["primaryKeyPosition"] = 1
    return Contract.model_validate(document)


ROWS = [
    ("a", "10", "5", None),
    ("b", "ten", "1.5", None),
    ("c", "", "", ""),
    ("", "11", "7", "x"),
]


def _problems(contract: Contract, tolerated: bool = False) -> list[tuple]:
    listing = problem_select(contract, tolerated)
    with duckdb.connect() as connection:
        connection.execute("CREATE SCHEMA raw")
        connection.execute(
            "CREATE TABLE raw.massive_splits (id VARCHAR, price VARCHAR, "
            "trades VARCHAR, note VARCHAR, _raw_sha256 VARCHAR, _period VARCHAR)"
        )
        connection.executemany(
            "INSERT INTO raw.massive_splits VALUES (?, ?, ?, ?, 'sha', 'p1')", ROWS
        )
        return sorted(connection.execute(str(listing)).fetchall(), key=str)


def test_each_unreadable_value_is_listed_with_its_reason_and_file() -> None:
    needed = (
        "a value is always expected here, and the publisher sent none that can be read"
    )
    whole = "the publisher sent something here that isn't a whole number"
    assert _problems(_contract()) == [
        ("id", needed, "", "sha", "p1"),
        ("price", needed, "", "sha", "p1"),
        ("price", needed, "ten", "sha", "p1"),
        ("trades", whole, "1.5", "sha", "p1"),
    ]


def test_a_written_reason_turns_one_column_into_a_warning() -> None:
    contract = _contract(tolerateUnreadable="The vendor sends 1.5 for a half lot.")
    assert [row[0] for row in _problems(contract, tolerated=True)] == ["trades"]
    assert {row[0] for row in _problems(contract)} == {"id", "price"}
    found = {c.name: c.severity for c in checks(contract) if c.listing}
    assert found == {"values_are_read": "error", "values_are_read_tolerated": "warning"}


@pytest.mark.parametrize("reason", ["", "  ", True])
def test_a_tolerated_column_needs_a_reason(reason) -> None:
    with pytest.raises(ValueError, match="written reason"):
        _contract(tolerateUnreadable=reason)
    prop = _property("DOUBLE", required=True, tolerateUnreadable="Because.")
    with pytest.raises(ValueError, match="written reason"):
        Property.model_validate(prop)


def test_no_shipped_column_tolerates_unreadable_values() -> None:
    for path in (CHECKOUT / "contracts").rglob("*.odcs.yaml"):
        assert "tolerateUnreadable" not in path.read_text()


def test_only_raw_columns_can_be_unreadable() -> None:
    path = CHECKOUT / "contracts" / "models" / "fct_daily_bars.odcs.yaml"
    document = copy.deepcopy(yaml.safe_load(path.read_text()))
    prop = next(p for p in document["schema"][0]["properties"] if not p.get("required"))
    prop.setdefault("customProperties", []).append(
        {"property": "tolerateUnreadable", "value": "No."}
    )
    with pytest.raises(ValueError, match="unreadable"):
        Contract.model_validate(document)


# A build ---------------------------------------------------------------------


def test_one_unreadable_price_holds_the_build_and_is_named(tmp_path: Path) -> None:
    price_lake(tmp_path)
    first = build(tmp_path, NOW)
    bad = bar(DAYS[2], "SYNB", c="n/a"), bar(DAYS[2])
    save_day(tmp_path, DAYS[2], *bad, fetched=NOW + timedelta(hours=1))
    with pytest.raises(BuildFailed) as held:
        build(tmp_path, NOW)
    message = str(held.value)
    assert "massive_daily_bars.values_are_read" in message
    assert "close: 1 value(s), such as 'n/a', first in 2026-04-06" in message
    found = latest_build(tmp_path)
    assert found is not None and found[0].build_id == first.build_id
