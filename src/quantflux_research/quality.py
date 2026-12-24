"""Compile a contract's ODCS quality rules into SQL checks.

Each rule becomes one query that returns one number (the measured value) and a
condition on that number. transform_gen writes every check into the model's
schema as an `odcs_quality` dbt test, so `dbt build` runs it: a failed error
rule fails the build and LATEST stays on the last good warehouse; a failed
warning passes. build.py then measures every check again on the finished
warehouse and records value and status in the build manifest, so each result
can say which warnings its inputs carry.

{object} in a query stands for the model; the dbt macro and build.py each put
in the relation. {property} is filled in here.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from quantflux_research.contracts import OPERATORS, Contract, Quality

TABLE = "{object}"
LAYER_SCHEMA = {"intermediate": "intermediate", "marts": "marts"}


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def sql_value(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        raise ValueError("Quality values are numbers or text")
    if isinstance(value, int | float):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


@dataclass(frozen=True)
class Check:
    contract: str
    name: str
    column: str | None
    query: str
    operator: str
    threshold: tuple[float, ...]
    severity: Literal["error", "warning"]
    dimension: str
    description: str

    @property
    def condition(self) -> str:
        if len(self.threshold) == 2:
            low, high = self.threshold
            inside = f"value > {low!r} AND value < {high!r}"
            return inside if self.operator == "mustBeBetween" else f"NOT ({inside})"
        return f"value {OPERATORS[self.operator]} {self.threshold[0]!r}"

    def passes(self, value: float | None) -> bool:
        """The condition as the dbt test reads it; a missing value fails."""
        if value is None:
            return False
        if len(self.threshold) == 2:
            low, high = self.threshold
            inside = low < value < high
            return inside if self.operator == "mustBeBetween" else not inside
        limit = self.threshold[0]
        return {
            "mustBe": value == limit,
            "mustNotBe": value != limit,
            "mustBeGreaterThan": value > limit,
            "mustBeGreaterOrEqualTo": value >= limit,
            "mustBeLessThan": value < limit,
            "mustBeLessOrEqualTo": value <= limit,
        }[self.operator]

    @property
    def test_name(self) -> str:
        return f"odcs__{self.contract}__{self.name}"

    def sql(self, relation: str) -> str:
        """The measured value as one row, for the given relation."""
        return f"select ({self.query.replace(TABLE, relation)}) as value"


def relation(contract: Contract) -> str:
    schema = (
        "staging" if contract.kind_ == "raw" else LAYER_SCHEMA[contract.custom("layer")]
    )
    return f"{schema}.{quote(contract.model_name)}"


def _count(rule: Quality, column: str | None) -> str:
    """The number of offending rows (or the row count) as an aggregate over {object}."""
    args = rule.arguments or {}
    col = quote(column) if column else None
    if rule.metric == "rowCount":
        return "count(*)"
    if rule.metric == "duplicateValues":
        if col:
            return f"count({col}) - count(DISTINCT {col})"
        cols = ", ".join(quote(c) for c in args["properties"])
        distinct = f"select DISTINCT {cols} from {TABLE}"
        return f"count(*) - (select count(*) from ({distinct}))"
    if rule.metric == "nullValues":
        return f"count(*) FILTER (WHERE {col} IS NULL)"
    if rule.metric == "missingValues":
        values = [v for v in args["missingValues"] if v is not None]
        listed = f" OR {col} IN ({', '.join(map(sql_value, values))})" if values else ""
        return f"count(*) FILTER (WHERE {col} IS NULL{listed})"
    # invalidValues
    if "validValues" in args:
        valid = ", ".join(map(sql_value, args["validValues"]))
        bad = f"{col} NOT IN ({valid})"
    else:
        pattern = sql_value(args["pattern"])
        bad = f"NOT regexp_full_match(CAST({col} AS VARCHAR), {pattern})"
    return f"count(*) FILTER (WHERE {col} IS NOT NULL AND {bad})"


def query(rule: Quality, column: str | None) -> str:
    if rule.type == "sql":
        text = (rule.query or "").strip().rstrip(";")
        if "{property}" in text:
            if column is None:
                raise ValueError(f"{rule.name}: {{property}} in a table rule")
            text = text.replace("{property}", quote(column))
        return text
    count = _count(rule, column)
    if rule.unit == "percent":
        share = f"coalesce(100.0 * ({count}) / nullif(count(*), 0), 0)"
        return f"select {share} from {TABLE}"
    return f"select {count} from {TABLE}"


def checks(contract: Contract) -> list[Check]:
    return [
        Check(
            contract=contract.id,
            name=rule.name,
            column=column,
            query=query(rule, column),
            operator=rule.operator,
            threshold=tuple(
                float(v)
                for v in (
                    getattr(rule, rule.operator)
                    if rule.operator.endswith("Between")
                    else [getattr(rule, rule.operator)]
                )
            ),
            severity=rule.severity,
            dimension=rule.dimension,
            description=rule.description,
        )
        for column, rule in contract.quality_rules()
    ]


class QualityResult(BaseModel):
    """One rule's outcome in one build, as dbt decided it, with its measured value."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    contract: str
    rule: str
    column: str | None
    dimension: str
    severity: Literal["error", "warning"]
    condition: str
    status: Literal["pass", "warn", "fail", "error", "skipped", "not_run"]
    value: float | None


def read_run_results(path: Path) -> dict[str, str]:
    """dbt's status for each test and model node, by node name."""
    if not path.exists():
        return {}
    results = json.loads(path.read_text())["results"]
    # unique_id is <type>.<package>.<name>, and a test adds .<hash>.
    return {r["unique_id"].split(".")[2]: str(r["status"]) for r in results}


def measure(warehouse: Path, contracts: dict[str, Contract]) -> dict[str, float | None]:
    """Each check's value on a built warehouse, None where its model is missing."""
    import duckdb

    values: dict[str, float | None] = {}
    if not warehouse.exists():
        return values
    with duckdb.connect(str(warehouse), read_only=True) as connection:
        for contract in contracts.values():
            for check in checks(contract):
                try:
                    row = connection.execute(check.sql(relation(contract))).fetchone()
                except duckdb.Error:
                    values[check.test_name] = None
                    continue
                value = row[0] if row else None
                values[check.test_name] = None if value is None else float(value)
    return values


def results(
    contracts: dict[str, Contract],
    statuses: dict[str, str],
    values: dict[str, float | None],
) -> list[QualityResult]:
    out = []
    for contract in contracts.values():
        for check in checks(contract):
            status = statuses.get(check.test_name, "not_run")
            out.append(
                QualityResult(
                    contract=contract.id,
                    rule=check.name,
                    column=check.column,
                    dimension=check.dimension,
                    severity=check.severity,
                    condition=check.condition,
                    status=status if status in STATUSES else "error",
                    value=values.get(check.test_name),
                )
            )
    return out


STATUSES = {"pass", "warn", "fail", "error", "skipped", "not_run"}
