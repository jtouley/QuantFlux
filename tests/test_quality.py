"""Data quality: ODCS quality rules, anomaly checks, ODCS/ODPS conformance.

Every row here is synthetic (hard rule 11).
"""

import json
import shutil
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import duckdb
import pytest
import yaml
from test_prices import NOW, bar_start_ms, grouped, price_lake, respond

from quantflux_research import vendor_json
from quantflux_research.build import BuildFailed, BuildManifest, build, latest_build
from quantflux_research.contracts import Contract, Quality, load_contracts
from quantflux_research.products import load_products
from quantflux_research.quality import QualityResult, checks, query, relation
from quantflux_research.query import upstream_contracts
from quantflux_research.registry import load_catalog
from quantflux_research.standards import SCHEMAS, conform, load_schema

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
    products = load_products(load_contracts(CHECKOUT / "contracts"))
    assert set(products) == {
        "insider-activity",
        "institutional-holdings",
        "daily-prices",
        "insider-event-returns",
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
    schema = str(CHECKOUT / "standards" / SCHEMAS["odcs"])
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
        ({"type": "sql", "mustBe": 0}, "names a metric"),
        ({"type": "sql", "query": "select 1", "mustBe": 0}, "reads"),
        ({"metric": "missingValues", "mustBe": 0}, "takes missingValues"),
        ({"metric": "invalidValues", "mustBe": 0}, "validValues or pattern"),
        ({"metric": "rowCount", "unit": "percent", "mustBe": 0}, "in rows"),
        ({"metric": "nullValues", "mustBe": 0, "severity": "fatal"}, "severity"),
        ({"metric": "nullValues", "mustBe": 0, "dimension": None}, "dimension"),
    ],
)
def test_quality_rules_refuse_mistakes(rule: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Quality.model_validate(RULE | rule)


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
    ],
)
def test_rule_placement_is_checked(table, column, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        Contract.model_validate(_with_rules(table, column))


def _measure(rule: dict, column: str | None, rows: list[tuple]) -> float:
    q = query(Quality.model_validate(RULE | rule), column)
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


def test_conditions_fail_closed() -> None:
    contract = Contract.model_validate(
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
    found = {c.name: c for c in checks(contract)}
    assert found["between"].condition == "value > 1.0 AND value < 3.0"
    assert found["outside"].condition == "NOT (value > 1.0 AND value < 3.0)"
    # Both ends are outside "between", as ODCS defines it.
    assert found["between"].passes(2) and not found["between"].passes(3)
    assert found["outside"].passes(3) and not found["outside"].passes(2)
    assert found["under"].passes(2) and not found["under"].passes(3)
    assert not found["under"].passes(None)
    assert found["under"].test_name == "odcs__massive_splits__under"
    assert relation(contract) == 'staging."stg_massive_splits"'


def test_rules_become_dbt_tests() -> None:
    schema = yaml.safe_load(
        (CHECKOUT / "transform/models/marts/fct_daily_bars.yml").read_text()
    )
    tests = [
        t["odcs_quality"]
        for t in schema["models"][0]["data_tests"]
        if "odcs_quality" in t
    ]
    by_name = {t["name"]: t for t in tests}
    move = by_name["odcs__fct_daily_bars__market_wide_move"]
    assert move["config"]["severity"] == "error"
    assert move["arguments"]["condition"] == "value < 0.15"
    assert "{object}" in move["arguments"]["query"]
    assert by_name["odcs__fct_daily_bars__fresh_bars"]["config"]["severity"] == "warn"


# Products --------------------------------------------------------------------


def _products(tmp_path: Path, edit) -> Path:
    directory = tmp_path / "products"
    shutil.copytree(CHECKOUT / "products", directory)
    path = directory / "daily-prices.odps.yaml"
    document = yaml.safe_load(path.read_text())
    edit(document)
    path.write_text(yaml.safe_dump(document))
    return directory


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (lambda d: d["inputPorts"][0].update(version="9.9.9"), "not 9.9.9"),
        (lambda d: d["inputPorts"][0].update(contractId="nope"), "no contract nope"),
        (lambda d: d["inputPorts"].pop(), "not an input"),
        (
            lambda d: d["inputPorts"].append(
                {"name": "x", "version": "1.0.0", "contractId": "sec_13f_coverpage"}
            ),
            "inputs no output reads",
        ),
        (lambda d: d.update(id="other"), "file name"),
        (lambda d: d.update(outputPorts=[]), "at least one output"),
    ],
)
def test_products_are_checked(tmp_path: Path, edit, message: str) -> None:
    contracts = load_contracts(CHECKOUT / "contracts")
    with pytest.raises(ValueError, match=message):
        load_products(contracts, _products(tmp_path, edit))


def test_a_mart_has_exactly_one_product(tmp_path: Path) -> None:
    contracts = load_contracts(CHECKOUT / "contracts")
    directory = _products(tmp_path, lambda d: None)
    path = directory / "daily-prices.odps.yaml"
    text = path.read_text()
    path.unlink()
    with pytest.raises(ValueError, match="no product lists.*fct_daily_bars"):
        load_products(contracts, directory)
    for name in ("daily-prices", "z-prices"):
        copy = text.replace("id: daily-prices", f"id: {name}")
        (directory / f"{name}.odps.yaml").write_text(copy)
    with pytest.raises(ValueError, match="already an output of daily-prices"):
        load_products(contracts, directory)


# Builds ----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vendor_json, "_wait", lambda source, started: None)


def _add_day(root: Path, day: date, high: float, low: float) -> None:
    body = json.loads(grouped(0))
    for row in body["results"]:
        row.update(t=bar_start_ms(day), h=high, l=low, o=low, c=low, vw=low)
    vendor_json.ingest_massive_daily(
        root,
        load_catalog()["massive-stocks-daily"],
        day,
        respond({"/v2/": json.dumps(body).encode()}),
    )


@pytest.mark.parametrize(
    ("day", "high", "low", "rule"),
    [
        (date(2026, 3, 9), 9.0, 11.0, "ohlc_consistent"),
        (date(2026, 3, 20), 11.0, 10.9, "no_missing_trading_days"),
        (date(2026, 3, 9), 0.002, 0.001, "market_wide_move"),
    ],
)
def test_bad_data_never_becomes_latest(
    tmp_path: Path, day: date, high: float, low: float, rule: str
) -> None:
    price_lake(tmp_path)
    first = build(tmp_path, NOW)
    _add_day(tmp_path, day, high, low)
    with pytest.raises(BuildFailed, match=rule):
        build(tmp_path, NOW + timedelta(days=1))
    found = latest_build(tmp_path)
    assert found is not None and found[0].build_id == first.build_id
    newest = max(
        (tmp_path / "builds").glob("*/quality.json"), key=lambda p: p.parent.name
    )
    failed = json.loads(newest.read_text())
    statuses = {r["rule"]: r["status"] for r in failed}
    assert statuses[rule] == "fail"


def test_warnings_are_recorded_and_passed_on(tmp_path: Path) -> None:
    price_lake(tmp_path)
    manifest = build(tmp_path, NOW)
    by_rule = {(r.contract, r.rule): r for r in manifest.quality}
    assert len(by_rule) == sum(len(checks(c)) for c in load_contracts().values())
    # The synthetic splits include one with a zero side: dropped, and warned.
    zero = by_rule[("massive_splits", "positive_ratio")]
    assert (zero.status, zero.value, zero.severity) == ("warn", 1.0, "warning")
    assert by_rule[("massive_daily_bars", "ohlc_consistent")].status == "pass"
    assert by_rule[("massive_daily_bars", "ohlc_consistent")].value == 0.0
    upstream = {c.id for c in upstream_contracts("fct_daily_bars")}
    assert "massive_splits" in upstream and "sec_13f_infotable" not in upstream
    warned = manifest.quality_for(upstream)
    assert zero in warned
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
