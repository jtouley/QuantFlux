"""Contract SQL is one read-only read of the contract's own columns: our generate
refuses anything else. covenant's tests hold the guard's other cases."""

import re

import pytest
from contract_fixtures import document, table
from covenant.contracts import ContractError, Table
from covenant.generate import generate

from quantflux_research.project import project, tables


def _with_query(query: str) -> Table:
    changed = document("massive_splits")
    changed["schema"][0]["quality"] = [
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
    return table(changed)


def _refused(contract: Table, message: str) -> str:
    """What our generate says of the contracts with this one in place of its own."""
    with pytest.raises(ValueError, match=re.escape(message)) as refused:
        generate(project(), tables() | {contract.id: contract})
    assert type(refused.value).__name__ == "ContractSqlRefused"
    return str(refused.value)


def test_a_read_of_our_calendar_passes() -> None:
    query = (
        "select count(*) from (select execution_date from {object} "
        "except select day from {calendar})"
    )
    contract = _with_query(query)
    generate(project(), tables() | {contract.id: contract})


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("select count(*) from {object}, read_csv('/etc/passwd')", "table function"),
        ("select count(*) from {object}, glob('/*')", "table function"),
        ("select count(current_setting('x')) from {object}", "not on the list"),
        ("select count(getvariable('x')) from {object}", "not on the list"),
        ("ATTACH '{object}' AS x", "not one SELECT"),
        ("PRAGMA table_info('{object}')", "not one SELECT"),
        ("SET memory_limit = '{object}'", "not one SELECT"),
        ("select count(*), 1 from {object}", "no number"),
    ],
)
def test_anything_else_is_refused(query: str, message: str) -> None:
    assert "massive_splits.r" in _refused(_with_query(query), message)


def test_a_query_that_dbt_would_run_as_a_template_is_no_contract() -> None:
    with pytest.raises(ContractError, match="template"):
        _with_query("select count(*) from {object} where '{{ x }}' = ''")


def _with_expression(expression: str, key: str = "expression") -> Table:
    changed = document("fct_insider_transactions")
    if key == "filter":
        for entry in changed["customProperties"]:
            if entry["property"] == "filter":
                entry["value"] = expression
    else:
        for prop in changed["schema"][0]["properties"]:
            if prop["name"] == "is_open_market":
                prop["customProperties"][0]["value"] = expression
    return table(changed)


@pytest.mark.parametrize("key", ["expression", "filter"])
@pytest.mark.parametrize(
    ("expression", "message"),
    [
        ("(select true from read_csv('/x'))", "table function"),
        ("(select true from marts.fct_daily_bars)", "not its own table"),
        ("true, false", "not one expression"),
        ("trans_date < current_date()", "current_date can differ between two builds"),
        ("trans_date < current_timestamp", "current_timestamp can differ"),
        ("true; drop table x", "not one SELECT or expression"),
    ],
)
def test_column_expressions_and_filters_are_guarded(key, expression, message) -> None:
    _refused(_with_expression(expression, key), message)


def test_every_shipped_contract_passes() -> None:
    generate(project(), tables())


def test_an_expression_reads_what_its_contract_defines_above_it() -> None:
    changed = document("int_13f_filings")
    columns = changed["schema"][0]["properties"]
    (original,) = [c for c in columns if c["name"] == "is_original"]
    assert "submission_type" in str(original["customProperties"])
    columns.remove(original)
    columns.insert(0, original)
    # is_original is now above the column it reads, which DuckDB would refuse later.
    said = _refused(table(changed), "is_original")
    assert re.search("is_original.*submission_type", said)
