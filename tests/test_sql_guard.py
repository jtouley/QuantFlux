"""Contract SQL is one read-only read of the contract's own columns."""

import re
from pathlib import Path

import pytest
import yaml

from quantflux_research.contracts import Contract, load_contracts
from quantflux_research.sql_guard import ContractSqlRefused, guard
from quantflux_research.transform_gen import Resolver, generate

CHECKOUT = Path(__file__).resolve().parents[1]


def _with_query(query: str) -> Contract:
    path = CHECKOUT / "contracts" / "massive_splits.odcs.yaml"
    document = yaml.safe_load(path.read_text())
    document["schema"][0]["quality"] = [
        {
            "name": "r",
            "description": "A rule.",
            "type": "sql",
            "query": query,
            "mustBe": 0,
            "dimension": "accuracy",
            "severity": "error",
        }
    ]
    return Contract.model_validate(document)


@pytest.mark.parametrize(
    "query",
    [
        "select count(*) from {object} where split_to <= 0",
        "with f as (select _period, count(*) as n from {object} group by 1) "
        "select count(*) from f where n < (select median(n) from f)",
        "select count(*) from (select execution_date from {object} "
        "except select day from {calendar})",
    ],
)
def test_a_read_of_the_contracts_own_columns_passes(query: str) -> None:
    guard(_with_query(query), None)


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("select count(*) from {object}, read_csv('/etc/passwd')", "table function"),
        ("select count(*) from {object}, glob('/*')", "table function"),
        ("select count(*) from {object} join read_text('/x') t on true", "function"),
        ("select count(*) from {object}, '/etc/passwd'", "not its own table"),
        ("select count(*) from {object}, raw.massive_dividends", "not its own table"),
        ("select count(*) from {object}, duckdb_settings()", "table function"),
        ("select count(getenv('HOME')) from {object}", "getenv is not on the list"),
        ("select count(current_setting('x')) from {object}", "not on the list"),
        ("select count(getvariable('x')) from {object}", "not on the list"),
        ("select count(random()) from {object}", "random is not on the list"),
        ("select count(*) from {object} using sample 1", "sample"),
        ("select 0 from {object}; drop table x", "not one SELECT"),
        ("COPY {object} TO '/tmp/x'", "not one SELECT"),
        ("ATTACH '{object}' AS x", "not one SELECT"),
        ("PRAGMA table_info('{object}')", "not one SELECT"),
        ("INSTALL httpfs -- {object}", "not one SELECT"),
        ("SET memory_limit = '{object}'", "not one SELECT"),
        ("delete from {object}", "not one SELECT"),
        ("select count(nope) from {object}", "nope"),
        ("select max(split_to) from {object}", "no number for a table with no rows"),
        ("select count(*), 1 from {object}", "no number"),
        ("select count(*) from {object} where '{{ x }}' = ''", "template"),
    ],
)
def test_anything_else_is_refused(query: str, message: str) -> None:
    with pytest.raises(ContractSqlRefused, match=re.escape(message)) as refused:
        guard(_with_query(query), None)
    assert "massive_splits.r" in str(refused.value)


def _with_expression(expression: str, key: str = "expression") -> dict[str, Contract]:
    contracts = load_contracts(CHECKOUT / "contracts")
    path = CHECKOUT / "contracts" / "models" / "fct_insider_transactions.odcs.yaml"
    document = yaml.safe_load(path.read_text())
    if key == "filter":
        for entry in document["customProperties"]:
            if entry["property"] == "filter":
                entry["value"] = expression
    else:
        for prop in document["schema"][0]["properties"]:
            if prop["name"] == "is_open_market":
                prop["customProperties"][0]["value"] = expression
    contract = Contract.model_validate(document)
    return contracts | {contract.id: contract}


@pytest.mark.parametrize("key", ["expression", "filter"])
@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ("(select true from read_csv('/x'))", "table function"),
        ("(select true from marts.fct_daily_bars)", "not its own table"),
        ("getenv('HOME') = 'x'", "getenv"),
        ("nope = 'P'", "nope"),
        ("true) or (true", "not one SELECT or expression"),
        ("true -- and nothing after", "not one SELECT or expression"),
        ("true, false", "not one expression"),
        ("trans_date < current_date", "current_date can differ between two builds"),
        ("trans_date < current_date()", "current_date can differ between two builds"),
        ("trans_date < current_timestamp", "current_timestamp can differ"),
        ("first(trans_code) = 'P'", "first can differ between two builds"),
        ("true; drop table x", "not one SELECT or expression"),
    ],
)
def test_column_expressions_and_filters_are_guarded(key, expression, message) -> None:
    with pytest.raises(ContractSqlRefused, match=re.escape(message)):
        generate(_with_expression(expression, key))


def test_every_shipped_contract_passes() -> None:
    contracts = load_contracts(CHECKOUT / "contracts")
    resolver = Resolver(contracts)
    for contract in contracts.values():
        source = contract.custom("source")
        guard(contract, resolver.model(source) if source else None)


def test_an_expression_reads_what_its_contract_defines_above_it() -> None:
    contracts = load_contracts(CHECKOUT / "contracts")
    path = CHECKOUT / "contracts" / "models" / "int_13f_filings.odcs.yaml"
    document = yaml.safe_load(path.read_text())
    columns = document["schema"][0]["properties"]
    (original,) = [c for c in columns if c["name"] == "is_original"]
    assert "submission_type" in str(original["customProperties"])
    columns.remove(original)
    columns.insert(0, original)
    moved = Contract.model_validate(document)
    # is_original is now above the column it reads, which DuckDB would refuse later.
    with pytest.raises(ContractSqlRefused, match="is_original.*submission_type"):
        generate(contracts | {moved.id: moved})
