"""Compile a contract's ODCS quality rules into SQL checks.

Each rule becomes one query that returns one number (the measured value) and a
condition on that number. transform_gen writes every check into the model's
schema as an `odcs_check` dbt test, so `dbt build` runs it: a failed error rule
fails the build and LATEST stays on the last good warehouse; a failed warning
passes. build.py then measures every check again on the finished warehouse and
records value and status in the build manifest, so each result can say which
warnings its inputs carry.

Three outcomes other than a pass are kept apart (ported, with the checks below,
from health-data-registry's quality.py):

- fail, or warn: the rule ran and the data is outside its bound.
- error: the rule could not run, or returned no number.
- not_evaluated: a value rule found no value in its column to judge.

The last two hold the build whatever the rule's severity.

Beside the contract's own rules, some checks are generated. Every raw contract
gets has_rows (its source has files in the pin, so it has rows),
rows_raw_to_staging (staging kept every row) and values_are_read (staging could
read every value, see staging.py). Every column with an `enum` gets a check that
it holds only the listed values: a warning, unless the contract writes its own
invalidValues rule for the column.

{object} in a query stands for the model and {calendar} for the NYSE sessions;
the dbt macro and build.py each put in the relations. {property} is filled in
here.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, get_args

from pydantic import BaseModel, ConfigDict

from quantflux_research.contracts import OPERATORS, Contract, Property, Quality
from quantflux_research.staging import problem_select, quote, raw_relation

TABLE = "{object}"
CALENDAR = "{calendar}"
CALENDAR_RELATION = 'calendar."nyse_sessions"'
LAYER_SCHEMA = {"intermediate": "intermediate", "marts": "marts"}
Status = Literal["pass", "warn", "fail", "error", "not_evaluated", "skipped", "not_run"]
HELD = ("fail", "error", "not_evaluated")
EXAMPLES = 3


def sql_value(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        raise ValueError("Quality values are numbers or text")
    if isinstance(value, int | float):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def dbt_name(contract: str, rule: str) -> str:
    if rule.startswith("values_are_read"):
        return f"{contract}_{rule}"
    return f"odcs__{contract}__{rule}"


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
    # A value rule: a missing number means its column holds nothing to judge.
    judges_values: bool = False
    # The rows that break the check, for a dbt test that lists them.
    listing: str | None = None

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
        return dbt_name(self.contract, self.name)

    def sql(self, relation: str, calendar: str = CALENDAR_RELATION) -> str:
        """The measured value as one row, for the given relation."""
        query = self.query.replace(TABLE, relation).replace(CALENDAR, calendar)
        return f"select ({query}) as value"


def relation(contract: Contract) -> str:
    schema = (
        "staging" if contract.kind_ == "raw" else LAYER_SCHEMA[contract.custom("layer")]
    )
    return f"{schema}.{quote(contract.model_name)}"


def _invalid(args: dict[str, Any], col: str, enum: tuple[str, ...]) -> str:
    if "pattern" in args:
        pattern = sql_value(args["pattern"])
        bad = f"NOT regexp_full_match(CAST({col} AS VARCHAR), {pattern})"
    else:
        valid = ", ".join(map(sql_value, args.get("validValues") or enum))
        bad = f"{col} NOT IN ({valid})"
    count = f"count(*) FILTER (WHERE {col} IS NOT NULL AND {bad})"
    if not args:  # the enum's own list: an empty column is not its question
        return count
    return f"CASE WHEN count(*) = 0 OR count({col}) > 0 THEN {count} END"


def _count(rule: Quality, column: str | None, enum: tuple[str, ...]) -> str:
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
    return _invalid(args, str(col), enum)


def query(rule: Quality, column: str | None, enum: tuple[str, ...] = ()) -> str:
    if rule.type == "sql":
        text = (rule.query or "").strip().rstrip(";")
        if "{property}" in text:
            if column is None:
                raise ValueError(f"{rule.name}: {{property}} in a table rule")
            text = text.replace("{property}", quote(column))
        return text
    count = _count(rule, column, enum)
    if rule.unit == "percent":
        # A missing count stays missing: no share is made of it.
        share = f"CASE WHEN count(*) = 0 THEN 0 ELSE 100.0 * ({count}) / count(*) END"
        return f"select {share} from {TABLE}"
    return f"select {count} from {TABLE}"


def _threshold(rule: Quality) -> tuple[float, ...]:
    bound = getattr(rule, rule.operator)
    return tuple(map(float, bound if isinstance(bound, tuple) else (bound,)))


def _own(contract: Contract, column: str | None, rule: Quality) -> Check:
    """One rule the contract writes itself."""
    enum = tuple(v.value for v in contract.column(column).enum) if column else ()
    return Check(
        contract=contract.id,
        name=rule.name,
        column=column,
        query=query(rule, column, enum),
        operator=rule.operator,
        threshold=_threshold(rule),
        severity=rule.severity,
        dimension=rule.dimension,
        description=rule.description,
        judges_values=rule.metric == "invalidValues",
    )


def own_checks(contract: Contract) -> list[Check]:
    return [_own(contract, column, rule) for column, rule in contract.quality_rules()]


def _none(
    contract: Contract, name: str, query: str, dimension: str, description: str, **more
) -> Check:
    """A generated check that counts what breaks it, and passes at zero."""
    defaults = {"column": None, "severity": "error"}
    return Check(
        contract=contract.id,
        name=name,
        query=query,
        operator="mustBe",
        threshold=(0.0,),
        dimension=dimension,
        description=description,
        **(defaults | more),
    )


# A file this small says nothing by a column it leaves empty.
EMPTY_COLUMN_ROWS = 20


def _empty_columns(contract: Contract) -> Check | None:
    """A column a file sends wholly empty: its other rules pass on no values, and a
    mart that keeps rows by it silently loses the file. Ported from
    health-data-registry's fill_rate_rules, and asked of each file."""
    optional = [
        f"count({quote(prop.name)})"
        for prop in contract.table.properties
        if not prop.required and not prop.custom("mayBeAbsent")
    ]
    if not optional:
        return None
    files = (
        f"select count(*) as n, [{', '.join(optional)}] as filled from {TABLE} "
        "group by _period"
    )
    columns = (
        "select n, unnest(filled) as filled, generate_subscripts(filled, 1) as col "
        f"from ({files})"
    )
    usual = "sum(filled) over (partition by col) / sum(n) over (partition by col)"
    return _none(
        contract,
        "columns_have_values",
        f"select count(*) from (select n, filled, {usual} as usual from ({columns})) "
        f"where filled = 0 and n >= {EMPTY_COLUMN_ROWS} "
        "and (usual = 0 or usual * n >= 10)",
        "completeness",
        "No file leaves a column wholly empty that other files fill often enough for "
        "ten values to be expected, and no column is empty in every file.",
    )


def _load_checks(contract: Contract) -> list[Check]:
    """What every raw contract is asked: rows arrived, were all kept and all read."""
    source = sql_value(contract.custom("catalogSource"))
    found = [
        _none(
            contract,
            "has_rows",
            "select CASE WHEN count(*) > 0 THEN 0 ELSE (select files from "
            f"raw.pinned_files where source = {source}) END from {TABLE}",
            "completeness",
            "A source with files in the build's pin gives rows. Counts the pinned "
            "files that gave none.",
        ),
        _none(
            contract,
            "rows_raw_to_staging",
            f"select abs(count(*) - (select count(*) from {raw_relation(contract)})) "
            f"from {TABLE}",
            "consistency",
            "Staging has exactly as many rows as the publisher's files it types.",
        ),
    ]
    empty = _empty_columns(contract)
    found += [empty] if empty else []
    for tolerated, name, severity in (
        (False, "values_are_read", "error"),
        (True, "values_are_read_tolerated", "warning"),
    ):
        listing = problem_select(contract, tolerated)
        if listing is not None:
            found.append(
                _none(
                    contract,
                    name,
                    f"select count(*) from ({listing}) as unread",
                    "conformity",
                    "Staging could read every value as its contract's type. Lists each "
                    "one it could not: column, reason, value as sent and file.",
                    severity=severity,
                    listing=listing,
                )
            )
    return found


def _enum_check(contract: Contract, prop: Property) -> Check | None:
    own = [r for r in prop.quality if r.metric == "invalidValues"]
    if not prop.enum or any("pattern" not in (r.arguments or {}) for r in own):
        return None
    col = quote(prop.name)
    values = tuple(v.value for v in prop.enum)
    return _none(
        contract,
        f"enum_{prop.name}",
        f"select {_invalid({}, col, values)} from {TABLE}",
        "conformity",
        f"Every {prop.name} is one the contract lists; another is new, to review.",
        column=prop.name,
        severity="warning",
    )


def checks(contract: Contract) -> list[Check]:
    """The generated checks and the contract's own rules, names unique."""
    found = _load_checks(contract) if contract.kind_ == "raw" else []
    found += own_checks(contract)
    listed = (_enum_check(contract, prop) for prop in contract.table.properties)
    found += [check for check in listed if check is not None]
    names = [check.name for check in found]
    if len(set(names)) != len(names):
        raise ValueError(f"{contract.id}: a rule takes a generated check's name")
    return found


class QualityResult(BaseModel):
    """One rule's outcome in one build, as dbt decided it, with its measured value."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    contract: str
    rule: str
    column: str | None
    dimension: str
    severity: Literal["error", "warning"]
    condition: str
    status: Status
    value: float | None


def _status(result: dict[str, Any]) -> str:
    # The odcs_check macro raises this text when a value rule had nothing to judge.
    if result["status"] == "error" and "Not evaluated:" in str(result.get("message")):
        return "not_evaluated"
    return str(result["status"])


def read_run_results(path: Path) -> dict[str, str]:
    """dbt's status for each test and model node, by node name."""
    if not path.exists():
        return {}
    results = json.loads(path.read_text())["results"]
    # unique_id is <type>.<package>.<name>, and a test adds .<hash>.
    return {r["unique_id"].split(".")[2]: _status(r) for r in results}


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
                    status=status if status in get_args(Status) else "error",
                    value=values.get(check.test_name),
                )
            )
    return out


def unreadable(warehouse: Path, contract: Contract) -> list[str]:
    """Per column, how many values staging could not read, why, and a few of them."""
    import duckdb

    listing = problem_select(contract, tolerated=False)
    with duckdb.connect(str(warehouse), read_only=True) as connection:
        rows = connection.execute(
            "select column_name, reason, count(*), "
            "(list(DISTINCT coalesce(value_as_sent, '') order by "
            f"coalesce(value_as_sent, '')))[1:{EXAMPLES}], min(_period) "
            f"from ({listing}) group by all order by all"
        ).fetchall()
    return [
        f"{column}: {count:,} value(s), such as "
        # The publisher's text is data: quoted, escaped and cut short.
        f"{', '.join(repr(v[:40]) for v in examples)}, first in {period} ({reason})"
        for column, reason, count, examples, period in rows
    ]


def failures(
    quality: list[QualityResult], contracts: dict[str, Contract], warehouse: Path
) -> list[str]:
    """The rules that held a build, one line each. release.judge names every node."""
    lines = []
    for r in quality:
        if r.status not in HELD:
            continue
        said = {
            "fail": f"{r.value}, needs {r.condition}",
            "error": "could not run or returned no number, so nothing was judged",
            "not_evaluated": f"no row has a value in {r.column}, so nothing was judged",
        }[r.status]
        if r.rule == "values_are_read" and r.status == "fail":
            said = "; ".join(unreadable(warehouse, contracts[r.contract]))
        lines.append(f"{r.contract}.{r.rule} ({r.dimension}): {said}")
    return lines
