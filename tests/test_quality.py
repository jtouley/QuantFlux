"""Data quality: ODCS quality rules, anomaly checks, ODCS/ODPS conformance.

Every row here is synthetic (hard rule 11).
"""

import json
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import duckdb
import pytest
import yaml
from contract_fixtures import rule as checked_rule
from contract_fixtures import table as checked
from covenant.build.run import BuildFailed, BuildManifest, latest_build
from covenant.contracts import Column, Table
from covenant.products import load_products
from covenant.project import Project
from covenant.quality import (
    Check,
    QualityResult,
    checks,
    failures,
    measure,
    read_run_results,
    relation,
    results,
    rule_query,
)
from covenant.standards import FOLDER, SCHEMAS, conform, load_schema
from price_fixtures import DAYS, NOW, bar, price_lake, save_day, save_dividends

from quantflux_research.build import build
from quantflux_research.project import project, tables
from quantflux_research.query import upstream_contracts

CHECKOUT = Path(__file__).resolve().parents[1]
RULE = {
    "name": "r",
    "description": "A rule.",
    "dimension": "accuracy",
    "severity": "error",
}


# Conformance to the official standards ---------------------------------------


def test_every_contract_and_product_conforms() -> None:
    for path in (CHECKOUT / "contracts").rglob("*.odcs.yaml"):
        conform("odcs", yaml.safe_load(path.read_text()), path.name)
    for path in (CHECKOUT / "products").glob("*.odps.yaml"):
        conform("odps", yaml.safe_load(path.read_text()), path.name)
    products = load_products(project(), tables())
    assert set(products) == {
        "insider-activity",
        "institutional-holdings",
        "daily-prices",
        "insider-event-returns",
        "security-identifiers",
    }


def test_documents_outside_the_standards_are_refused() -> None:
    path = CHECKOUT / "contracts" / "massive_splits.odcs.yaml"
    document = yaml.safe_load(path.read_text())
    document["schema"][0]["quality"][0]["dimension"] = "vibes"
    with pytest.raises(ValueError, match="does not conform to odcs"):
        conform("odcs", document, "x")
    with pytest.raises(ValueError, match="does not conform to odps"):
        conform("odps", {"apiVersion": "v1.0.0", "kind": "DataProduct", "id": "x"}, "x")


def test_a_wrong_value_is_reported_without_its_neighbours() -> None:
    path = CHECKOUT / "contracts" / "massive_splits.odcs.yaml"
    document = yaml.safe_load(path.read_text())
    document["schema"][0]["quality"][0]["severity"] = 7
    with pytest.raises(ValueError) as error:
        conform("odcs", document, "x")
    assert "schema/0/quality/0/severity: 7 is not of type" in str(error.value)
    assert "nevaluated" not in str(error.value)


def test_a_changed_standard_is_refused(tmp_path: Path) -> None:
    path = tmp_path / SCHEMAS["odcs"]
    with pytest.raises(ValueError, match="missing or is not the text Bitol published"):
        load_schema("odcs", path)
    path.write_text("{}")
    with pytest.raises(ValueError, match="is not the text Bitol published"):
        load_schema("odcs", path)


def test_the_odcs_skill_finds_no_error_or_deprecated_field() -> None:
    skill = CHECKOUT / ".claude" / "skills" / "odcs-data-contracts"
    paths = sorted(map(str, (CHECKOUT / "contracts").rglob("*.odcs.yaml")))
    schema = str(FOLDER / SCHEMAS["odcs"])
    command = [sys.executable, str(skill / "scripts" / "validate_contract.py")]
    result = subprocess.run(
        [*command, "--json", "--schema", schema, *paths], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert [r["file"] for r in json.loads(result.stdout) if r["warnings"]] == []


# Rules -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rule", "message"),
    [
        ({"metric": "rowCount", "mustBe": 1, "mustNotBe": 2}, "exactly one operator"),
        ({"metric": "rowCount"}, "exactly one operator"),
        ({"metric": "rowCount", "mustBeBetween": [2, 2]}, "low first"),
        ({"type": "sql", "mustBe": 0}, "the query reads"),
        ({"type": "sql", "query": "select 1", "mustBe": 0}, "reads"),
        ({"metric": "missingValues", "mustBe": 0}, "takes missingValues"),
        ({"metric": "rowCount", "unit": "percent", "mustBe": 0}, "in rows"),
        ({"metric": "nullValues", "mustBe": 0, "severity": "fatal"}, "severity"),
    ],
)
def test_quality_rules_refuse_mistakes(rule: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        checked_rule(RULE | rule)


def _with_rules(table: list[dict] = (), column: list[dict] = ()) -> dict:
    document = yaml.safe_load(
        (CHECKOUT / "contracts" / "massive_splits.odcs.yaml").read_text()
    )
    document["schema"][0]["quality"] = list(table)
    document["schema"][0]["properties"][1]["quality"] = list(column)
    return document


@pytest.mark.parametrize(
    ("table", "column", "message"),
    [
        ([RULE | {"metric": "nullValues", "mustBe": 0}], [], "is a column rule"),
        ([RULE | {"metric": "duplicateValues", "mustBe": 0}], [], "lists properties"),
        (
            [
                RULE
                | {
                    "metric": "duplicateValues",
                    "mustBe": 0,
                    "arguments": {"properties": ["nope"]},
                }
            ],
            [],
            "lists properties",
        ),
        ([], [RULE | {"metric": "rowCount", "mustBe": 0}], "is a table rule"),
        (
            [RULE | {"metric": "rowCount", "mustBe": 0}],
            [RULE | {"metric": "nullValues", "mustBe": 0}],
            "names repeat",
        ),
        (
            [],
            [RULE | {"metric": "invalidValues", "mustBe": 0}],
            "validValues or pattern, or reads the column's enum",
        ),
        (
            [RULE | {"name": "has_rows", "metric": "rowCount", "mustBe": 0}],
            [],
            "covenant writes the check has_rows itself",
        ),
        ([{k: v for k, v in RULE.items() if k != "dimension"}], [], "no dimension"),
    ],
)
def test_rule_placement_is_checked(table, column, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        checks(checked(_with_rules(table, column)), tables())


def _measure(rule: dict, column: str | None, rows: list[tuple]) -> float | None:
    kinds = {"symbol": "varchar", "ratio": "double"}
    on = Column({"name": column, "physicalType": kinds[column]}) if column else None
    q = rule_query(checked_rule(RULE | rule), on)
    with duckdb.connect() as connection:
        connection.execute("create table t (symbol varchar, ratio double)")
        if rows:
            connection.executemany("insert into t values (?, ?)", rows)
        return connection.execute(q.replace("{object}", "t")).fetchone()[0]


ROWS = [("A", 1.0), ("A", 2.0), ("b", None), ("C", 0.0), (None, 5.0)]


@pytest.mark.parametrize(
    ("rule", "column", "rows", "expected"),
    [
        ({"metric": "rowCount", "mustBe": 0}, None, ROWS, 5),
        ({"metric": "nullValues", "mustBe": 0}, "ratio", ROWS, 1),
        ({"metric": "nullValues", "unit": "percent", "mustBe": 0}, "ratio", ROWS, 20),
        ({"metric": "nullValues", "unit": "percent", "mustBe": 0}, "ratio", [], 0),
        (
            {
                "metric": "missingValues",
                "arguments": {"missingValues": [0.0, None]},
                "mustBe": 0,
            },
            "ratio",
            ROWS,
            2,
        ),
        (
            {"metric": "invalidValues", "arguments": {"pattern": "[A-Z]"}, "mustBe": 0},
            "symbol",
            ROWS,
            1,
        ),
        (
            {
                "metric": "invalidValues",
                "arguments": {"validValues": ["A", "C"]},
                "mustBe": 0,
            },
            "symbol",
            ROWS,
            1,
        ),
        ({"metric": "duplicateValues", "mustBe": 0}, "symbol", ROWS, 1),
        (
            {
                "metric": "duplicateValues",
                "arguments": {"properties": ["symbol", "ratio"]},
                "mustBe": 0,
            },
            None,
            ROWS + [("A", 1.0)],
            1,
        ),
        (
            {
                "type": "sql",
                "query": "select max({property}) from {object}",
                "mustBe": 0,
            },
            "ratio",
            ROWS,
            5,
        ),
    ],
)
def test_metrics_compile_to_counts(rule, column, rows, expected) -> None:
    assert _measure(rule, column, rows) == pytest.approx(expected)


NO_VALUES = [(None, 1.0), (None, 2.0)]


@pytest.mark.parametrize("unit", ["rows", "percent"])
def test_a_value_rule_on_an_empty_column_judges_nothing(unit: str) -> None:
    rule = {
        "metric": "invalidValues",
        "arguments": {"pattern": "[A-Z]"},
        "unit": unit,
        "mustBe": 0,
    }
    assert _measure(rule, "symbol", NO_VALUES) is None
    assert _measure(rule, "symbol", []) == 0  # no rows at all is has_rows' question


# Values a column may take ------------------------------------------------------


def _with_enum(enum: list[dict], *rules: dict, kind: str = "VARCHAR") -> Table:
    document = _with_rules(column=list(rules))
    logical = {"VARCHAR": "string", "DOUBLE": "number"}[kind]
    document["schema"][0]["properties"][1].update(
        enum=enum, physicalType=kind, logicalType=logical
    )
    return checked(document)


def test_an_enum_becomes_a_warning_on_the_values_it_lists() -> None:
    contract = _with_enum([{"value": "A", "label": "First"}, {"value": "it's"}])
    column = contract.columns[1].name
    check = {c.name: c for c in checks(contract, tables())}[f"enum_{column}"]
    assert (check.severity, check.condition) == ("warning", "value = 0.0")
    with duckdb.connect() as connection:
        connection.execute(f"create table t ({column} varchar)")  # noqa: S608
        connection.executemany(
            "insert into t values (?)", [["A"], ["it's"], [None], ["B"], ["B"]]
        )
        assert connection.execute(check.sql({"{object}": "t"})).fetchone() == (2,)
        connection.execute("update t set " + column + " = null")
        assert connection.execute(check.sql({"{object}": "t"})).fetchone() == (0,)


def test_a_rule_of_its_own_replaces_the_generated_enum_check() -> None:
    listed = [{"value": "A"}, {"value": "B"}]
    own = RULE | {"name": "known", "metric": "invalidValues", "mustBe": 0}
    found = {c.name: c for c in checks(_with_enum(listed, own), tables())}
    assert not any(name.startswith("enum_") for name in found)
    assert found["known"].severity == "error"
    assert "NOT IN ('A', 'B')" in found["known"].query
    # A pattern judges the form, not the list: both stay.
    form = own | {"arguments": {"pattern": "[A-Z]"}}
    names = {c.name for c in checks(_with_enum(listed, form), tables())}
    assert "known" in names and any(name.startswith("enum_") for name in names)


@pytest.mark.parametrize(
    ("enum", "kind", "message"),
    [
        ([{"value": "A"}, {"value": "A"}], "VARCHAR", "non-unique elements"),
        ([{"value": "1"}], "DOUBLE", "not of the column's type"),
        ([{"value": "A", "label": ""}], "VARCHAR", "label"),
        ([{"value": "A", "meaning": "x"}], "VARCHAR", "'meaning' was unexpected"),
    ],
)
def test_a_wrong_enum_is_refused(enum, kind, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _with_enum(enum, kind=kind)


def test_every_enum_in_the_contracts_is_checked_once() -> None:
    judged = 0
    for contract in tables().values():
        found = checks(contract, tables())
        for prop in contract.columns:
            if prop.enum:
                (check,) = [c for c in found if c.column == prop.name]
                assert all(f"'{item.value}'" in check.query for item in prop.enum)
                judged += 1
    assert judged >= 9


# Checks every raw contract gets ----------------------------------------------


def _raw_checks(raw: int, staged: int, files: int | None) -> dict[str, float | None]:
    """has_rows and rows_raw_to_staging on tables of these sizes."""
    contract = tables()["massive_splits"]
    found = {c.name: c for c in checks(contract, tables())}
    with duckdb.connect() as connection:
        connection.execute("create schema raw")
        connection.execute("create table raw.pinned_files (source text, files bigint)")
        if files is not None:
            connection.execute(
                "insert into raw.pinned_files values ('massive-splits', ?)", [files]
            )
        for name, size in (("raw.massive_splits", raw), ("t", staged)):
            connection.execute(f"create table {name} as from range({size})")  # noqa: S608
        return {
            name: connection.execute(found[name].sql({"{object}": "t"})).fetchone()[0]
            for name in ("has_rows", "rows_raw_to_staging")
        }


@pytest.mark.parametrize(
    ("raw", "staged", "files", "has_rows", "lost"),
    [
        (3, 3, 2, 0, 0),
        (0, 0, 0, 0, 0),  # a source nobody has fetched yet
        (0, 0, 2, 2, 0),  # two files gave no rows
        (0, 0, None, None, 0),  # nothing pinned, so it cannot be judged
        (5, 3, 2, 0, 2),
        (3, 4, 2, 0, 1),
    ],
)
def test_files_give_rows_and_staging_keeps_them(
    raw, staged, files, has_rows, lost
) -> None:
    assert _raw_checks(raw, staged, files) == {
        "has_rows": has_rows,
        "rows_raw_to_staging": lost,
    }


def _met(check: Check, value: float | None) -> bool:
    """Whether the measured value passes, as the generated dbt test decides it."""
    with duckdb.connect() as con:
        found = con.execute(
            f"select {check.condition} from (select ?::DOUBLE as value)", [value]
        ).fetchone()
    return found == (True,)


def test_conditions_fail_closed() -> None:
    contract = checked(
        _with_rules(
            [
                RULE
                | {"name": "between", "metric": "rowCount", "mustBeBetween": [1, 3]},
                RULE
                | {"name": "outside", "metric": "rowCount", "mustNotBeBetween": [1, 3]},
                RULE | {"name": "under", "metric": "rowCount", "mustBeLessThan": 3},
            ]
        )
    )
    found = {c.name: c for c in checks(contract, tables())}
    assert found["between"].condition == "value > 1.0 AND value < 3.0"
    assert found["outside"].condition == "NOT (value > 1.0 AND value < 3.0)"
    # Both ends are outside "between", as ODCS defines it.
    assert _met(found["between"], 2) and not _met(found["between"], 3)
    assert _met(found["outside"], 3) and not _met(found["outside"], 2)
    assert _met(found["under"], 2) and not _met(found["under"], 3)
    assert not _met(found["under"], None)
    assert found["under"].test_name == "odcs__massive_splits__under"
    assert relation(contract) == 'staging."stg_massive_splits"'


def _data_tests(model: str, kind: str) -> dict[str, dict]:
    path = CHECKOUT / "transform" / "models" / f"{model}.yml"
    listed = yaml.safe_load(path.read_text())["models"][0]["data_tests"]
    return {t[kind]["name"]: t[kind] for t in listed if kind in t}


def test_rules_become_dbt_tests() -> None:
    by_name = _data_tests("marts/fct_daily_bars", "odcs_check")
    move = by_name["odcs__fct_daily_bars__market_wide_move"]
    assert move["config"]["severity"] == "error"
    assert move["arguments"]["condition"] == "value < 0.15"
    assert "{object}" in move["arguments"]["measure_sql"]
    assert by_name["odcs__fct_daily_bars__fresh_bars"]["config"]["severity"] == "warn"
    kinds = _data_tests("staging/stg_massive_dividends", "odcs_check")
    judge = {name: t["arguments"]["nothing_to_judge"] for name, t in kinds.items()}
    assert judge["odcs__massive_dividends__currency_code"] is True
    assert judge["odcs__massive_dividends__positive_cash"] is False


def test_every_raw_contract_lists_its_unreadable_values() -> None:
    raw = [c for c in tables().values() if c.is_raw]
    for contract in raw:
        found = _data_tests(f"staging/{contract.model_name}", "values_are_read")
        test = found[f"{contract.id}_values_are_read"]
        assert test["config"]["severity"] == "error"
    assert len(raw) == 11


# Outcomes ----------------------------------------------------------------------


def test_could_not_run_is_not_the_same_as_failed(tmp_path: Path) -> None:
    contract = tables()["massive_dividends"]
    rules = {"positive_cash": "fail", "has_rows": "error", "currency_code": "error"}
    said = {
        "has_rows": "Invalid Input Error: The check returned no number, so ...",
        "currency_code": "Invalid Input Error: Not evaluated: no row has a value",
    }
    nodes = [
        {
            "unique_id": f"test.quantflux.odcs__massive_dividends__{rule}.abc123",
            "status": status,
            "message": said.get(rule),
        }
        for rule, status in rules.items()
    ]
    path = tmp_path / "run_results.json"
    path.write_text(json.dumps({"results": nodes}))
    statuses = read_run_results(path)
    contracts = {contract.id: contract}
    measured = measure(tmp_path / "none", contracts, statuses)
    found = results(contracts, statuses, measured)
    by_rule = {r.rule: r.status for r in found}
    assert by_rule["positive_cash"] == "fail"
    assert by_rule["has_rows"] == "error"
    assert by_rule["currency_code"] == "not_evaluated"
    assert by_rule["rows_raw_to_staging"] == "not_run"
    lines = failures(found, contracts, tmp_path / "none", [])
    assert len(lines) == 3
    assert any("could not run or returned no number" in line for line in lines)
    assert any("no row has a value in currency" in line for line in lines)


# Products --------------------------------------------------------------------


def _products(tmp_path: Path, edit) -> Project:
    directory = tmp_path / "products"
    shutil.copytree(CHECKOUT / "products", directory)
    path = directory / "daily-prices.odps.yaml"
    document = yaml.safe_load(path.read_text())
    edit(document)
    path.write_text(yaml.safe_dump(document))
    return Project(tmp_path, project().config)


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (lambda d: d["inputPorts"][0].update(version="9.9.9"), "not 9.9.9"),
        (lambda d: d["inputPorts"][0].update(contractId="nope"), "no contract nope"),
        (lambda d: d["inputPorts"].pop(), "read what is no input: massive_dividends"),
        (
            lambda d: d["inputPorts"].append(
                {
                    "name": "x",
                    "version": tables()["sec_13f_coverpage"].version,
                    "contractId": "sec_13f_coverpage",
                }
            ),
            "inputs no output reads",
        ),
        (lambda d: d.update(id="other"), "file name"),
        (lambda d: d.update(outputPorts=[]), "at least one output"),
    ],
)
def test_products_are_checked(tmp_path: Path, edit, message: str) -> None:
    contracts = tables()
    with pytest.raises(ValueError, match=message):
        load_products(_products(tmp_path, edit), contracts)


def test_a_mart_has_exactly_one_product(tmp_path: Path) -> None:
    contracts = tables()
    root = _products(tmp_path, lambda d: None)
    directory = root.root / "products"
    path = directory / "daily-prices.odps.yaml"
    text = path.read_text()
    path.unlink()
    with pytest.raises(ValueError, match="no product serves fct_daily_bars"):
        load_products(root, contracts)
    for name in ("daily-prices", "z-prices"):
        copy = text.replace("id: daily-prices", f"id: {name}")
        (directory / f"{name}.odps.yaml").write_text(copy)
    with pytest.raises(ValueError, match="already an output of daily-prices"):
        load_products(root, contracts)


# Builds ----------------------------------------------------------------------


def _statuses(root: Path) -> dict[tuple[str, str], str]:
    """Each rule's outcome in the lake's last build, passed or not."""
    newest = max(
        (root / "builds").glob("*/quality.json"), key=lambda p: p.stat().st_mtime_ns
    )
    return {
        (r["contract"], r["rule"]): r["status"] for r in json.loads(newest.read_text())
    }


GOOD_FRIDAY, TUESDAY = date(2026, 4, 3), date(2026, 4, 14)


@pytest.mark.parametrize(
    ("bars", "rule"),
    [
        ([bar(date(2026, 4, 9), h=9.0, l=11.0)], "ohlc_consistent"),
        # Thursday 9, Friday 10 and Monday 13 April have no file.
        ([bar(TUESDAY)], "no_missing_trading_days"),
        ([bar(GOOD_FRIDAY)], "bars_only_on_sessions"),
        # A bar past the declared calendar fails until the calendar is extended.
        ([bar(date(2029, 1, 2))], "bars_only_on_sessions"),
        ([bar(date(2026, 4, 9), "SYNB", c="ten")], "values_are_read"),
    ],
)
def test_bad_data_never_becomes_latest(tmp_path: Path, bars, rule: str) -> None:
    price_lake(tmp_path)
    first = build(tmp_path, NOW)
    save_day(tmp_path, date(2026, 4, 9), *bars)
    with pytest.raises(BuildFailed, match=f"massive_daily_bars.{rule}"):
        build(tmp_path, NOW)
    found = latest_build(tmp_path)
    assert found is not None and found[0].build_id == first.build_id
    assert _statuses(tmp_path)[("massive_daily_bars", rule)] == "fail"


def test_a_market_wide_jump_never_becomes_latest(tmp_path: Path) -> None:
    price_lake(tmp_path)
    save_day(tmp_path, date(2026, 4, 9), bar(date(2026, 4, 9), close=0.001))
    with pytest.raises(BuildFailed, match="market_wide_move"):
        build(tmp_path, NOW)
    assert latest_build(tmp_path) is None


def test_an_ordinary_tuesday_is_missed_and_a_holiday_is_not(tmp_path: Path) -> None:
    # DAYS leaves out Good Friday, and the calendar does too.
    price_lake(tmp_path)
    manifest = build(tmp_path, NOW)
    by_rule = {(r.contract, r.rule): r for r in manifest.quality}
    for contract in ("massive_daily_bars", "fct_daily_bars"):
        for rule in ("no_missing_trading_days", "bars_only_on_sessions"):
            assert by_rule[(contract, rule)].status == "pass"
    tuesday = date(2026, 4, 7)
    assert tuesday in DAYS
    other = tmp_path / "other"
    price_lake(other, [day for day in DAYS if day != tuesday])
    with pytest.raises(BuildFailed, match="massive_daily_bars.no_missing_trading_days"):
        build(other, NOW)
    assert latest_build(other) is None


def test_a_column_with_no_values_holds_the_build(tmp_path: Path) -> None:
    price_lake(tmp_path)
    save_dividends(tmp_path, {"currency": None}, {"currency": ""})
    with pytest.raises(BuildFailed, match="no row has a value in currency"):
        build(tmp_path, NOW)
    key = ("massive_dividends", "currency_code")
    assert _statuses(tmp_path)[key] == "not_evaluated"


def test_warnings_are_recorded_and_passed_on(tmp_path: Path) -> None:
    price_lake(tmp_path)
    save_dividends(tmp_path, {}, {"dividend_type": "recurring"})
    manifest = build(tmp_path, NOW)
    by_rule = {(r.contract, r.rule): r for r in manifest.quality}
    assert len(by_rule) == sum(len(checks(c, tables())) for c in tables().values())
    new = by_rule[("massive_dividends", "enum_dividend_type")]
    assert (new.status, new.value, new.severity) == ("warn", 1.0, "warning")
    assert by_rule[("massive_daily_bars", "ohlc_consistent")].status == "pass"
    # Massive's data is private: a number that a rule's own SQL measures is not kept.
    assert by_rule[("massive_daily_bars", "ohlc_consistent")].value_hidden
    # A source nobody has fetched holds nothing back, and its rules judged nothing.
    assert by_rule[("sec_13f_infotable", "has_rows")].status == "no_data"
    upstream = {c.id for c in upstream_contracts("fct_daily_bars")}
    assert "massive_dividends" in upstream and "sec_13f_infotable" not in upstream
    warned = manifest.quality_for(upstream)
    assert new in warned
    assert all(r.status != "pass" and r.contract in upstream for r in warned)
    stored = BuildManifest.model_validate_json(
        (tmp_path / "builds" / manifest.build_id / "manifest.json").read_text()
    )
    assert stored.quality == manifest.quality


def test_older_manifests_still_read() -> None:
    result = QualityResult(
        contract="c",
        rule="r",
        column=None,
        dimension="accuracy",
        severity="warning",
        condition="value = 0",
        status="warn",
        value=1.0,
    )
    assert result.model_dump()["status"] == "warn"
    assert BuildManifest.model_fields["quality"].default == ()
