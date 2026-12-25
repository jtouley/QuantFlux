"""Compile named research tools to SQL from reviewed semantic metrics.

Each semantic/metrics/<id>.yaml names one mart, the entity a caller asks about,
a point-in-time window, fixed filters, the dimensions a caller may group by,
and the measures. Every column is checked against the mart's contract when the
metric loads. Callers pass only values (an entity, an as-of time, a window
size, dimensions from the list); values are bound as parameters, never spliced
into SQL. The answer carries the CSV, the SQL that ran, the method line, the
metric's caveats and the build's provenance down to each raw file's hash.

A screen asks the same metrics about every symbol at once: each condition names
a declared measure, an operator from a list and a number.

How a measure says what it must not be added across (non_additive and its
reason) and unpinned_non_additive are ported from health-data-registry's
registry.py; answering a long range in parts, tied to one version of the data,
follows its paging.py.
"""

import csv
import io
import re
from collections import Counter
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Any, Literal

import duckdb
import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from quantflux_research.build import BuildManifest, file_sha256, latest_build
from quantflux_research.calendar import EXCHANGE
from quantflux_research.contracts import Contract, load_contracts, stale_contracts
from quantflux_research.csv_file import CsvFile
from quantflux_research.quality import QualityResult
from quantflux_research.registry import load_catalog
from quantflux_research.sec_datasets import DatasetFile
from quantflux_research.securities import MODELS as SECURITY_MODELS
from quantflux_research.securities import SecurityUsed, resolve
from quantflux_research.vendor_json import JsonFile

NUMERIC = re.compile(r"^(BIGINT|DOUBLE|DECIMAL\([0-9, ]+\))$")
Operator = Literal["=", "!=", "<", ">", "<=", ">="]
ADDS_UP = frozenset({"sum", "pooled_mean", "pooled_stderr"})
SPANNED = frozenset({"latest", "change"})
SCREEN_DEFAULT_ROWS = 50
SCREEN_MAX_ROWS = 500


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Condition(Strict):
    column: str
    op: Operator
    value: bool | int | float | str


class Measure(Strict):
    """One aggregate. pooled_mean and pooled_stderr combine rows that each hold
    a sum (`column`), a sum of squares (`squares`) and a count (`count`), as a
    derived-output mart stores them, into the mean and its standard error.
    latest is the column on the last day the mart has in the window, and change
    its growth since the first; an entity with no row on that day has no value.
    none reads the column as stored, one row per date."""

    agg: Literal[
        "none",
        "count",
        "count_distinct",
        "sum",
        "min",
        "max",
        "latest",
        "change",
        "pooled_mean",
        "pooled_stderr",
    ]
    column: str | None = None
    count: str | None = None
    squares: str | None = None
    when: Condition | None = None
    # For a change: the column that must be the same on both days, or the change
    # is not known and has no value.
    within: str | None = None
    # The column whose values this measure is never added across, such as the
    # quarter a balance is held at; false when it adds up across every column.
    # A measure that adds rows up must say one or the other.
    non_additive: Annotated[str, Field(min_length=1)] | Literal[False] | None = None
    non_additive_reason: str | None = None
    # True for a count of shares: blank across a change of CUSIP that changed what one
    # share is, such as a reverse split. Only a metric with linked_cusips says it.
    per_share_basis: bool = False
    description: str = Field(min_length=1)

    @model_validator(mode="after")
    def consistent(self) -> "Measure":
        if (self.agg == "count") != (self.column is None):
            raise ValueError("count takes no column; every other aggregate takes one")
        pooled = self.agg.startswith("pooled_")
        if pooled != (self.count is not None) or (
            (self.agg == "pooled_stderr") != (self.squares is not None)
        ):
            raise ValueError(
                "pooled_mean takes column and count; pooled_stderr also squares; "
                "no other aggregate takes either"
            )
        if self.when is not None and (pooled or self.agg in ("none", *SPANNED)):
            raise ValueError(f"a {self.agg} measure takes no when")
        if self.within is not None and self.agg != "change":
            raise ValueError("only a change takes within")
        if bool(self.non_additive) != bool((self.non_additive_reason or "").strip()):
            raise ValueError("a non_additive column and its reason go together")
        return self

    def columns(self) -> list[str]:
        return [c for c in (self.column, self.count, self.squares) if c is not None]


class Entity(Strict):
    column: str
    parameter: str = Field(pattern=r"^[a-z][a-z_]*$")
    pattern: str
    # True when the entity is a CUSIP: the question covers every CUSIP proven to be the
    # same security (securities.py), and may be asked by ticker.
    linked_cusips: bool = False


class Window(Strict):
    """days: rows available in the trailing days. periods: the latest periods.
    dates: rows between two dates the caller gives, where the size is the most
    rows one answer holds. spacing_days: the longest time from one period to the
    next, so a change is never read across a missing one."""

    kind: Literal["days", "periods", "dates"]
    column: str | None = None
    spacing_days: int | None = Field(default=None, gt=0)
    default: int = Field(gt=0)
    maximum: int = Field(gt=0)

    @model_validator(mode="after")
    def consistent(self) -> "Window":
        if (self.kind == "days") != (self.column is None):
            raise ValueError(
                "A periods or dates window names its column; a days window does not"
            )
        if self.default > self.maximum:
            raise ValueError("The default window exceeds the maximum")
        return self


class Metric(Strict):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    tool: str = Field(pattern=r"^(get|screen)_[a-z_]+$")
    description: str = Field(min_length=1)
    model: str
    time_column: str
    entity: Entity
    window: Window
    filters: tuple[Condition, ...] = ()
    dimensions: tuple[str, ...] = ()
    measures: dict[str, Measure] = Field(min_length=1)
    compare_previous: tuple[str, ...] = ()
    # True when screen_stocks may use the measures; the entity is then a ticker.
    screen: bool = False
    # A column that holds one value for a real entity. With several, the measures
    # would mix them, so a question about it is refused and a screen leaves it out.
    single_value_of: str | None = None
    method: str = Field(min_length=1)
    caveats: tuple[str, ...] = ()

    def check(self, contract: Contract) -> None:
        self._check_columns(contract)
        self._check_additive()
        self._check_grain(contract)
        shares = any(m.per_share_basis for m in self.measures.values())
        if (shares or self.entity.linked_cusips) and not (
            shares
            and _counted(self)
            and self.entity.linked_cusips
            and self.window.kind == "periods"
            and not self.dimensions
        ):
            raise ValueError(
                f"{self.id}: linked_cusips needs a periods window, no dimensions, a "
                "count_distinct measure and one that says per_share_basis"
            )
        if self.single_value_of is not None and self.window.kind != "days":
            raise ValueError(f"{self.id}: single_value_of needs a days window")
        if self.screen and (self.window.kind, self.entity.parameter) != (
            "days",
            "symbol",
        ):
            raise ValueError(f"{self.id}: a screen needs a days window per symbol")

    def _check_additive(self) -> None:
        for name, measure in self.measures.items():
            if measure.agg in ADDS_UP and measure.non_additive is None:
                raise ValueError(
                    f"{self.id}.{name} adds rows up, so it says non_additive: the "
                    "column it must not be added across, or false"
                )
        for name in unpinned_non_additive(self):
            measure = self.measures[name]
            raise ValueError(
                f"{self.id}.{name} would be added up across {measure.non_additive} "
                f"({measure.non_additive_reason}); group by it with a periods "
                "window, or fix it to one value with a filter"
            )

    def _check_grain(self, contract: Contract) -> None:
        """Measures read from single rows need a mart keyed by entity and day."""
        aggs = {m.agg for m in self.measures.values()}
        if ("none" in aggs) != (self.window.kind == "dates") or (
            "none" in aggs and (len(aggs) > 1 or self.dimensions)
        ):
            raise ValueError(
                f"{self.id}: a dates window reads every measure as stored (agg none), "
                "and no other window reads any"
            )
        key = {p.name: p.physicalType for p in contract.key}
        others = set(key) - {self.entity.column}
        if aggs & SPANNED and (
            self.window.kind != "days"
            or self.entity.column not in key
            or [key[k] for k in others] != ["DATE"]
        ):
            raise ValueError(
                f"{self.id}: latest and change need a days window over one row per day"
            )
        if self.window.kind == "dates" and (
            self.entity.column not in key or others != {self.window.column}
        ):
            raise ValueError(f"{self.id}: a dates window needs one row per date")

    def _check_columns(self, contract: Contract) -> None:
        """Every named column exists in the mart, with a type its use needs."""
        time = contract.column(self.time_column).physicalType
        if time != "TIMESTAMP WITH TIME ZONE":
            raise ValueError(f"{self.id}: the time column must be a timestamp")
        measures = self.measures.values()
        named = [self.entity.column, self.window.column, self.single_value_of]
        named += [c.column for c in self.filters]
        named += self.dimensions
        named += [m.when.column for m in measures if m.when]
        named += [m.non_additive for m in measures if m.non_additive]
        named += [m.within for m in measures if m.within]
        for name in filter(None, named):
            contract.column(name)
        for name, measure in self.measures.items():
            types = [contract.column(c).physicalType for c in measure.columns()]
            if measure.agg == "none" and types == ["DATE"]:
                continue  # read as stored
            if measure.agg not in ("count_distinct", "min", "max") and not all(
                NUMERIC.match(kind) for kind in types
            ):
                raise ValueError(f"{self.id}.{name}: only numbers are summed")
        unknown = set(self.compare_previous) - set(self.measures)
        if unknown or (self.compare_previous and self.window.kind != "periods"):
            raise ValueError(f"{self.id}: compare_previous needs period measures")
        if bool(self.compare_previous) != (self.window.spacing_days is not None):
            raise ValueError(
                f"{self.id}: compare_previous and spacing_days go together"
            )


def unpinned_non_additive(metric: Metric) -> list[str]:
    """The measures the metric would add up across their non_additive column.

    The column is safe when every answer row holds one value of it: it is the
    entity, the window's period, or fixed by the metric's own filters. An
    optional dimension does not count, since a caller may leave it out.
    """
    held = {metric.entity.column, metric.window.column}
    held |= {c.column for c in metric.filters if c.op == "="}
    return [
        name
        for name, m in metric.measures.items()
        if m.agg in ADDS_UP and m.non_additive and m.non_additive not in held
    ]


def check_one_declaration(metrics: dict[str, Metric]) -> None:
    """A column is a balance or not, whichever metric adds it up."""
    said: dict[tuple[str, str | None], str | Literal[False] | None] = {}
    for metric in metrics.values():
        for name, measure in metric.measures.items():
            if measure.agg not in ADDS_UP:
                continue
            column = (metric.model, measure.column)
            if said.setdefault(column, measure.non_additive) != measure.non_additive:
                raise ValueError(
                    f"{metric.id}.{name}: another metric declares {measure.column} "
                    f"of {metric.model} non_additive: {said[column]}"
                )


@cache
def load_metrics() -> dict[str, Metric]:
    directory = files("quantflux_research").joinpath("semantic/metrics")
    contracts = load_contracts()
    metrics: dict[str, Metric] = {}
    for entry in sorted(directory.iterdir(), key=lambda e: e.name):
        if not entry.name.endswith(".yaml"):
            continue
        metric = Metric.model_validate(yaml.safe_load(entry.read_text()))
        if entry.name != f"{metric.id}.yaml":
            raise ValueError(f"Metric file name does not match its id: {entry.name}")
        if metric.model not in contracts:
            raise ValueError(f"{metric.id}: no contract for {metric.model}")
        metric.check(contracts[metric.model])
        metrics[metric.id] = metric
    check_one_declaration(metrics)
    return metrics


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _condition(condition: Condition, args: list[Any]) -> str:
    args.append(condition.value)
    return f"{_q(condition.column)} {condition.op} ?"


def _spanned(measure: Measure, time_column: str) -> str:
    """`span` holds the first and last moment of the window (see _windowed)."""
    column, time = _q(measure.column or ""), _q(time_column)
    last = f"max({column}) FILTER (WHERE {time} = span.newest)"
    if measure.agg == "latest":
        return last
    first = (
        f"max({column}) FILTER (WHERE {time} = span.oldest AND {time} < span.newest)"
    )
    change = f"{last} / nullif({first}, 0) - 1"
    if measure.within is None:
        return change
    kept = _q(measure.within)
    ends = [
        f"max({kept}) FILTER (WHERE {time} = span.{e})" for e in ("oldest", "newest")
    ]
    return f"CASE WHEN {' = '.join(ends)} THEN {change} END"


def _measure(measure: Measure, args: list[Any], time_column: str = "") -> str:
    if measure.agg.startswith("pooled_"):
        total = f"sum({_q(measure.column or '')})"
        n = f"nullif(sum({_q(measure.count or '')}), 0)"
        if measure.agg == "pooled_mean":
            return f"{total} / {n}"
        squares = f"sum({_q(measure.squares or '')})"
        # Sample variance from the sums, over n, square-rooted.
        return (
            f"sqrt(greatest(({squares} - {total} * {total} / {n}) "
            f"/ nullif(sum({_q(measure.count or '')}) - 1, 0), 0) / {n})"
        )
    if measure.agg in SPANNED:
        return _spanned(measure, time_column)
    if measure.agg == "count":
        target = "*"
    else:
        target = _q(measure.column or "")
    distinct = "DISTINCT " if measure.agg == "count_distinct" else ""
    agg = "count" if measure.agg == "count_distinct" else measure.agg
    expression = f"{agg}({distinct}{target})"
    if measure.when is not None:
        expression += f" FILTER (WHERE {_condition(measure.when, args)})"
    return expression


REPLACED = "replaced_at"
SETTLED = "verdict_at"
FILED = "filed_cusips"  # the CUSIPs behind one answer row
BASIS = "share_basis"  # which of the security's share bases a row's shares count in


def _known(metric: Metric, as_of: datetime) -> tuple[list[str], list[Any]]:
    """The metric's rows that were available by as_of and still stood."""
    if as_of.tzinfo is None:
        raise ValueError("as_of needs a time zone")
    args: list[Any] = [as_of]
    where = [f"{_q(metric.time_column)} <= ?"]
    # A mart whose rows can be restated says until when each one stood.
    columns = load_contracts()[metric.model].table.properties
    if any(column.name == REPLACED for column in columns):
        where.append(f"coalesce({_q(REPLACED)} > ?, true)")
        args.append(as_of)
    where += [_condition(condition, args) for condition in metric.filters]
    return where, args


def _windowed(
    metric: Metric, table: str, as_of: datetime, days: int
) -> tuple[str, list[str], list[Any]]:
    """What to read from, and the conditions, for the known rows of a days window."""
    time = _q(metric.time_column)
    where, args = _known(metric, as_of)
    where.append(f"{time} > ? - to_days(CAST(? AS INTEGER))")
    args += [as_of, days]
    if not any(m.agg in SPANNED for m in metric.measures.values()):
        return table, where, args
    span = (
        f"(SELECT min({time}) AS oldest, max({time}) AS newest FROM {table} "  # noqa: S608
        f"WHERE {' AND '.join(where)}) AS span"
    )
    return f"{table}, {span}", where, [*args, *args]


def _check_question(
    metric: Metric, entity: str, window: int, group_by: tuple[str, ...]
) -> None:
    if not re.fullmatch(metric.entity.pattern, entity):
        raise ValueError(f"{metric.entity.parameter} is not in the expected form")
    if not 0 < window <= metric.window.maximum:
        raise ValueError(f"window must be 1 to {metric.window.maximum}")
    unknown = set(group_by) - set(metric.dimensions)
    if unknown or len(set(group_by)) != len(group_by):
        raise ValueError(
            f"group_by takes distinct values from {list(metric.dimensions)}"
        )


def _compile_dates(
    metric: Metric,
    table: str,
    where: list[str],
    args: list[Any],
    dates: tuple[date, date] | None,
) -> tuple[str, list[Any]]:
    if dates is None or dates[0] > dates[1]:
        raise ValueError("Give a start date and an end date, in order")
    day = _q(metric.window.column or "")
    select = [
        day,
        *(f"{_q(m.column or '')} AS {_q(n)}" for n, m in metric.measures.items()),
    ]
    where = [*where, f"{day} BETWEEN ? AND ?"]
    sql = (
        f"SELECT {', '.join(select)} FROM {table} "  # noqa: S608
        f"WHERE {' AND '.join(where)} ORDER BY {day}"
    )
    return sql, [*args, *dates]


def _unvalued(metric: Metric) -> dict[str, str]:
    """Per column a measure adds up that may be empty, the count of lines the
    sum leaves out. A total that says nothing about them reads as complete."""
    contract = load_contracts()[metric.model]
    added = {m.column for m in metric.measures.values() if m.agg == "sum" and m.column}
    return {
        f"lines_without_{column}": f"count(*) - count({_q(column)})"
        for column in sorted(added)
        if not contract.column(column).required
    }


def _counted(metric: Metric) -> str | None:
    """The column whose distinct values are the holders of a security."""
    aggs = [m for m in metric.measures.values() if m.agg == "count_distinct"]
    return aggs[0].column if aggs else None


def _by_basis(metric: Metric, linked: Mapping[str, int], args: list[Any]) -> list[str]:
    """Which CUSIPs each period was filed under and, where their shares are not alike,
    each share basis's own holders, lines and total (_one_basis reads them)."""
    column = _q(metric.entity.column)
    select = [f"string_agg(DISTINCT {column}, ' ' ORDER BY {column}) AS {_q(FILED)}"]
    numbers = sorted(set(linked.values()))
    for number in numbers if len(numbers) > 1 else ():
        cusips = [cusip for cusip, basis in linked.items() if basis == number]
        only = f"FILTER (WHERE {column} IN ({', '.join('?' for _ in cusips)}))"
        wanted = {"holders": f"count(DISTINCT {_q(_counted(metric) or '')})"}
        for name, measure in metric.measures.items():
            if measure.per_share_basis:
                wanted[name] = f"sum({_q(measure.column or '')})"
                wanted[f"lines_{name}"] = f"count({_q(measure.column or '')})"
        for name, value in wanted.items():
            select.append(f"{value} {only} AS {_q(f'basis{number}_{name}')}")
            args += cusips
    return select


def compile_metric(
    metric: Metric,
    schema: str,
    entity: str,
    as_of: datetime,
    window: int,
    group_by: tuple[str, ...],
    dates: tuple[date, date] | None = None,
    linked: Mapping[str, int] | None = None,
) -> tuple[str, list[Any]]:
    """The SQL and its bound values for one question. `linked` is every CUSIP the
    entity stands for, itself included, where the metric follows changes of CUSIP, and
    the number of the share basis each one counts in."""
    _check_question(metric, entity, window, group_by)
    if dates is not None and metric.window.kind != "dates":
        raise ValueError(f"{metric.id} takes no dates")
    table = f"{_q(schema)}.{_q(metric.model)}"
    asked = list(linked or [entity])
    marks = ", ".join("?" for _ in asked)
    about = f"{_q(metric.entity.column)} " + (f"IN ({marks})" if linked else "= ?")
    keys = list(group_by)
    if metric.window.kind == "days":
        source, where, args = _windowed(metric, table, as_of, window)
        where.append(about)
        args += asked
    else:
        source = table
        where, args = _known(metric, as_of)
        where.append(about)
        args += asked
        if metric.window.kind == "dates":
            return _compile_dates(metric, table, where, args, dates)
        period = _q(metric.window.column or "")
        where.append(
            f"{period} IN (SELECT DISTINCT {period} FROM {table} "
            f"WHERE {' AND '.join(where)} ORDER BY {period} DESC LIMIT ?)"
        )
        args = [*args, *args, window]
        keys.insert(0, metric.window.column or "")
    measure_args: list[Any] = []
    measures = [
        f"{_measure(m, measure_args, metric.time_column)} AS {_q(name)}"
        for name, m in metric.measures.items()
    ]
    measures += [f"{sql} AS {_q(name)}" for name, sql in _unvalued(metric).items()]
    if linked:
        measures += _by_basis(metric, linked, measure_args)
    select = [*(_q(k) for k in keys), *measures]
    sql = f"SELECT {', '.join(select)} FROM {source} WHERE {' AND '.join(where)}"  # noqa: S608
    if keys:
        positions = ", ".join(str(i + 1) for i in range(len(keys)))
        sql += f" GROUP BY {positions} ORDER BY {positions}"
    return sql, [*measure_args, *args]


class BuildProvenance(Strict):
    build_id: str
    built_at: AwareDatetime
    warehouse_sha256: str
    model: str
    model_contract_version: str
    sources: dict[str, list[DatasetFile | JsonFile | CsvFile]]
    quality_warnings: list[QualityResult] = Field(
        default_factory=list,
        description="Quality rules on this model or its inputs that did not pass "
        "in this build (warnings; an error rule that fails stops the build).",
    )
    files_not_shown: dict[str, int] = Field(
        default_factory=dict,
        description="Files per source left out of this answer. The recorded result "
        "(result_id) and the build's manifest list every one.",
    )

    def brief(self) -> "BuildProvenance":
        """The newest file of each source: a price build reads hundreds, and
        listing them all would bury a short answer."""
        return self.model_copy(
            update={
                "sources": {
                    s: sorted(files, key=lambda f: f.dataset_version)[-1:]
                    for s, files in self.sources.items()
                },
                "files_not_shown": {
                    s: len(files) - 1
                    for s, files in self.sources.items()
                    if len(files) > 1
                },
            }
        )


class MetricResult(Strict):
    tool: str
    metric: str
    parameters: dict[str, Any]
    as_of: AwareDatetime
    data_from: AwareDatetime | None = Field(
        description="When the oldest row this tool can read became available."
    )
    data_through: AwareDatetime | None = Field(
        description="When the newest row known at as_of became available, for any "
        "entity. Null: there are no rows at all."
    )
    not_covered: list[str] = Field(
        description="What was asked about and the data does not hold. Say it with "
        "the answer: a zero or a low count there is missing data, not no activity."
    )
    security: SecurityUsed | None = Field(
        default=None,
        description="Which CUSIPs the answer combines and why, and which it does not.",
    )
    columns: list[str]
    csv: str
    row_count: int
    total_rows: int = Field(description="Rows in the whole answer.")
    next: str | None = Field(
        default=None, description="How to ask for the rows this answer leaves out."
    )
    sql: str
    method: str
    caveats: list[str]
    provenance: BuildProvenance
    result_id: str | None = None


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (Decimal, int, float)):
        text = format(value, "f") if isinstance(value, Decimal) else str(value)
        # An exponent's zeros are not trailing zeros: 1.5e-10 is not 1.5e-1.
        plain = "." in text and "e" not in text
        return text.rstrip("0").rstrip(".") if plain else text
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


class SeveralEntities(ValueError):
    """The value asked about names more than one real entity in the window."""


def _check_single(
    connection: duckdb.DuckDBPyConnection,
    metric: Metric,
    entity: str,
    as_of: datetime,
    window: int,
) -> None:
    if metric.single_value_of is None:
        return
    table = f"marts.{_q(metric.model)}"
    source, where, args = _windowed(metric, table, as_of, window)
    where.append(f"{_q(metric.entity.column)} = ?")
    sql = (
        f"SELECT count(DISTINCT {_q(metric.single_value_of)}) FROM {source} "  # noqa: S608
        f"WHERE {' AND '.join(where)}"
    )
    found = connection.execute(sql, [*args, entity]).fetchall()[0][0]
    if found > 1:
        raise SeveralEntities(
            f"{found} different {metric.single_value_of} values report {entity} in "
            "this window, so its rows are not about one company. Ask about a window "
            "in which only one does."
        )


# The newest row may be this old before an answer says so: a long weekend, and the
# day a filing waits before it counts as available.
FRESH_DAYS = 5


class Coverage(Strict):
    """The span of rows a mart holds, and what a question asks beyond it."""

    oldest: AwareDatetime | None
    newest: AwareDatetime | None

    def missing(self, start: datetime | None, end: datetime) -> list[str]:
        if self.oldest is None or self.newest is None:
            return ["The warehouse holds no rows for this question."]
        notes = []
        if start is not None and self.oldest - start > timedelta(days=FRESH_DAYS):
            notes.append(
                f"The data starts on {self.oldest:%Y-%m-%d}; nothing between "
                f"{start:%Y-%m-%d} and then is in this answer."
            )
        behind = end - self.newest
        if behind > timedelta(days=FRESH_DAYS):
            notes.append(
                f"The newest data became available on {self.newest:%Y-%m-%d}, "
                f"{behind.days} days before {end:%Y-%m-%d}; nothing later is in this "
                "answer."
            )
        return notes


def _coverage(
    connection: duckdb.DuckDBPyConnection, metric: Metric, as_of: datetime
) -> Coverage:
    """Judged when asked, not when built: an old build is stale only later."""
    known = _q(metric.time_column)
    row = connection.execute(
        f"SELECT min({known}), max({known}) FROM marts.{_q(metric.model)} "  # noqa: S608
        f"WHERE {known} <= ?",
        [as_of],
    ).fetchall()[0]
    return Coverage(oldest=row[0], newest=row[1])


def _asked_span(
    metric: Metric, as_of: datetime, size: int, dates: tuple[date, date] | None
) -> tuple[datetime | None, datetime]:
    """The time a question covers. A periods window has no start of its own."""
    if dates is not None:
        first, last = (datetime.combine(day, time(23, 59), EXCHANGE) for day in dates)
        return first, min(last, as_of)
    start = as_of - timedelta(days=size) if metric.window.kind == "days" else None
    return start, as_of


def _with_changes(
    metric: Metric, columns: list[str], rows: list[tuple[Any, ...]]
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """Each period beside its change from the one before, blank when that one is
    not in the data: a change over two quarters is not a quarter's change."""
    if not metric.compare_previous:
        return columns, rows
    index = [columns.index(name) for name in metric.compare_previous]
    apart = timedelta(days=metric.window.spacing_days or 0)
    out = []
    basis = columns.index(BASIS) if BASIS in columns else None
    alike = {
        columns.index(name): not metric.measures[name].per_share_basis
        for name in metric.compare_previous
    }
    for i, row in enumerate(rows):
        previous = rows[i - 1] if i and row[0] - rows[i - 1][0] <= apart else None
        same = basis is None or not i or row[basis] == rows[i - 1][basis]
        changes = tuple(
            None
            if previous is None
            or row[j] is None
            or previous[j] is None
            or not (same or alike[j])
            else row[j] - previous[j]
            for j in index
        )
        out.append((*row, *changes))
    return [*columns, *(f"{n}_change" for n in metric.compare_previous)], out


# A quarter's shares are left blank when more than this part of its holders count them
# in another way than the rest: stray late reports are few, a change half made is not.
STRAY_HOLDERS = 0.1


def _row_in_one_basis(
    metric: Metric, cell: dict[str, Any], numbers: set[int]
) -> tuple[int, str | None]:
    """Put one quarter's shares in the basis most of its holders used, or none. Gives
    that basis and what to say about the other holders."""
    held = {n: cell[f"basis{n}_holders"] for n in sorted(numbers)}
    main = max(held, key=lambda n: held[n])
    strays = sum(held.values()) - held[main]
    mixed = strays > STRAY_HOLDERS * sum(held.values())
    shares = {n: m for n, m in metric.measures.items() if m.per_share_basis}
    for name, measure in shares.items():
        others = sum(cell[f"basis{n}_lines_{name}"] for n in numbers if n != main)
        cell[f"lines_without_{measure.column}"] += others
        cell[name] = None if mixed else cell[f"basis{main}_{name}"]
    if mixed:
        return main, "no shares, since its holders report two kinds"
    return main, f"shares leave out {strays} holder(s) of the other" if strays else None


def _one_basis(
    metric: Metric, columns: list[str], rows: list[tuple[Any, ...]], numbers: set[int]
) -> tuple[list[str], list[tuple[Any, ...]], list[str]]:
    """Each quarter's shares in one share basis only, with no change across two.

    After a one-for-ten reverse split under a new CUSIP, adding or comparing the two
    CUSIPs' shares would read as every holder selling nine tenths. A quarter counts the
    basis most of its holders used, and the others' lines as lines without shares.
    """
    if len(numbers) < 2:
        return columns, rows, []
    shown = [name for name in columns if not name.startswith("basis")]
    out, notes, before = [], [], None
    for row in rows:
        cell = dict(zip(columns, row, strict=True))
        main, said = _row_in_one_basis(metric, cell, numbers)
        if said:
            notes.append(f"{row[0]}: {said}")
        if before not in (None, main):
            notes.append(f"{row[0]}: shares are not compared with the quarter before")
        before = main
        out.append((*(cell[name] for name in shown), main))
    if notes:
        why = "One old share is not shown to be one new share across a CUSIP change. "
        notes = [why + "; ".join(notes) + ". Holders and value count everyone."]
    return [*shown, BASIS], out, notes


_verified: dict[tuple[str, int, int], str] = {}


def _check_warehouse(manifest: BuildManifest, path: Path) -> None:
    """The warehouse file is the one the build recorded (hashed once per process)."""
    stat = path.stat()
    key = (str(path), stat.st_size, stat.st_mtime_ns)
    if key not in _verified:
        _verified[key] = file_sha256(path)
    if _verified[key] != manifest.warehouse_sha256:
        raise ValueError("The warehouse differs from the one its build recorded")


def upstream_contracts(model: str, past_derived: bool = True) -> list[Contract]:
    """Every contract a model is built from, itself included, following `source`
    and `from`. With past_derived False the walk stops at a derivedOutput mart."""
    contracts = {c.model_name: c for c in load_contracts().values()}
    found: dict[str, Contract] = {}
    pending = [model]
    while pending:
        contract = contracts[pending.pop()]
        if contract.id in found:
            continue
        found[contract.id] = contract
        if contract.kind_ == "raw" or (
            not past_derived and contract.custom("derivedOutput")
        ):
            continue
        pending.append(contract.custom("source"))
        for prop in contract.table.properties:
            taken = prop.custom("from")
            if taken:
                pending.append(taken.split(".", 1)[0])
    return list(found.values())


def upstream_sources(model: str, past_derived: bool = True) -> list[str]:
    """The catalog sources a model is built from, following its contracts.

    With past_derived False the walk stops at a derivedOutput mart, whose rows
    hold no vendor data: the licence check reads it so.
    """
    return sorted(
        {
            c.custom("catalogSource")
            for c in upstream_contracts(model, past_derived)
            if c.kind_ == "raw"
        }
    )


def check_licence(model: str) -> None:
    """Refuse a model whose rows a metric would hand to the model as is.

    A source with raw_to_model false (vendor prices) may reach the model only as
    results derived from it, such as backtest scores, never as rows.
    """
    catalog = load_catalog()
    barred = [
        s
        for s in upstream_sources(model, past_derived=False)
        if not catalog[s].raw_to_model
    ]
    if barred:
        raise ValueError(
            f"{model} is built from {', '.join(barred)}, which may not be handed "
            "to a model; serve a derived result instead"
        )


def _models(metric: Metric) -> list[str]:
    """Every mart a metric's answer reads."""
    return [metric.model, *(SECURITY_MODELS if metric.entity.linked_cusips else ())]


def _open(root: Path, metrics: list[Metric]) -> tuple[BuildManifest, Path]:
    """The current build, once every metric's sources allow a model to read it and
    its rows are what the contracts now say they are."""
    models = [model for metric in metrics for model in _models(metric)]
    for model in models:
        check_licence(model)
    found = latest_build(root)
    if found is None:
        raise ValueError("No warehouse has been built; run quantflux-build")
    _check_warehouse(*found)
    needed = [c for model in models for c in upstream_contracts(model)]
    stale = stale_contracts(found[0].contracts, needed)
    if stale:
        raise ValueError(
            f"The warehouse was built under other contracts ({stale[0]}), so its rows "
            "may not mean what this tool says; run quantflux-build"
        )
    return found


def _provenance(
    manifest: BuildManifest, model: str, more: tuple[str, ...] = ()
) -> BuildProvenance:
    read = [model, *more]
    return BuildProvenance(
        build_id=manifest.build_id,
        built_at=manifest.built_at,
        warehouse_sha256=manifest.warehouse_sha256,
        model=model,
        model_contract_version=manifest.contracts[model],
        sources={
            s: manifest.inputs.get(s, [])
            for s in sorted({s for name in read for s in upstream_sources(name)})
        },
        quality_warnings=manifest.quality_for(
            {c.id for name in read for c in upstream_contracts(name)}
        ),
    )


def _csv(columns: list[str], rows: list[tuple[Any, ...]]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    writer.writerows([_cell(v) for v in row] for row in rows)
    return buffer.getvalue()


def _next_dates(
    metric: Metric, last: date, end: date, as_of: datetime, build_id: str
) -> str:
    return (
        f"This answer is not complete. Ask {metric.tool} again with start_date="
        f"{last + timedelta(days=1)}, end_date={end}, as_of={as_of.isoformat()} and "
        f"build_id={build_id} for the rows after {last}."
    )


def _judged_later(
    connection: duckdb.DuckDBPyConnection,
    metric: Metric,
    cusips: tuple[str, ...],
    periods: list[date],
    as_of: datetime,
) -> list[str]:
    """Which quarters of an answer rest on verdicts that could not be known at as_of.

    A 13F line's unit is judged from what other managers report for the quarter, and
    that is settled only once their reports are due."""
    columns = load_contracts()[metric.model].table.properties
    if not periods or not any(column.name == SETTLED for column in columns):
        return []
    where, args = _known(metric, as_of)
    period, settled = _q(metric.window.column or ""), _q(SETTLED)
    where += [
        f"{_q(metric.entity.column)} IN ({', '.join('?' for _ in cusips)})",
        f"{period} IN ({', '.join('?' for _ in periods)})",
        f"{settled} > ?",
    ]
    sql = (
        f"SELECT {period}, count(*), max({settled}) FROM marts.{_q(metric.model)} "  # noqa: S608
        f"WHERE {' AND '.join(where)} GROUP BY 1 ORDER BY 1"
    )
    rows = connection.execute(sql, [*args, *cusips, *periods, as_of]).fetchall()
    return [
        f"{lines} line(s) of {day} are read in dollars or thousands, or left out, by "
        f"other managers' reports made up to {until.astimezone(EXCHANGE):%Y-%m-%d}, "
        "after as_of. Nobody could have known those verdicts then; the count of "
        "holders does not depend on them."
        for day, lines, until in rows
    ]


def _security(
    connection: duckdb.DuckDBPyConnection,
    metric: Metric,
    entity: str,
    as_of: datetime,
    by_ticker: bool,
) -> SecurityUsed | None:
    """The CUSIPs a question covers, where the metric is about CUSIPs."""
    if not metric.entity.linked_cusips:
        if by_ticker:
            raise ValueError(f"{metric.id} is not asked by ticker")
        return None
    if by_ticker:
        return resolve(connection, as_of, ticker=entity)
    return resolve(connection, as_of, cusip=entity)


def run_metric(
    root: Path,
    metric_id: str,
    entity: str,
    as_of: datetime,
    window: int | None = None,
    group_by: tuple[str, ...] = (),
    dates: tuple[date, date] | None = None,
    build_id: str | None = None,
    by_ticker: bool = False,
) -> MetricResult:
    """Answer one question. build_id refuses any build but the one named, so
    the parts of a long answer never mix two versions of the data. by_ticker says the
    entity is a ticker where the metric is about CUSIPs."""
    metric = load_metrics()[metric_id]
    manifest, path = _open(root, [metric])
    if build_id not in (None, manifest.build_id):
        raise ValueError(
            "The warehouse was rebuilt since that answer; ask again from the first "
            "date without build_id, and set aside the rows you have"
        )
    size = metric.window.default if window is None else window
    if not by_ticker:
        _check_question(metric, entity, size, group_by)
    with duckdb.connect(str(path), read_only=True) as connection:
        security = _security(connection, metric, entity, as_of, by_ticker)
        about = security.combined[-1].cusip if security else entity
        linked = security.bases() if security else None
        sql, args = compile_metric(
            metric, "marts", about, as_of, size, group_by, dates, linked
        )
        _check_single(connection, metric, entity, as_of, size)
        coverage = _coverage(connection, metric, as_of)
        cursor = connection.execute(sql, args)
        columns = [d[0] for d in cursor.description]
        rows = cursor.fetchall()
        later = (
            _judged_later(
                connection, metric, tuple(linked or ()), [row[0] for row in rows], as_of
            )
            if linked
            else []
        )
    if security and linked:
        columns, rows, blank = _one_basis(metric, columns, rows, set(linked.values()))
        security = security.model_copy(update={"notes": [*security.notes, *blank]})
    columns, rows = _with_changes(metric, columns, rows)
    parameters: dict[str, Any] = {
        "ticker" if by_ticker else metric.entity.parameter: entity
    }
    total, following = len(rows), None
    if dates is None:
        parameters |= {metric.window.kind: size, "group_by": list(group_by)}
    else:
        parameters |= {"start_date": f"{dates[0]}", "end_date": f"{dates[1]}"}
        parameters["limit"] = size
        rows = rows[:size]
        if total > size:
            following = _next_dates(
                metric, rows[-1][0], dates[1], as_of, manifest.build_id
            )
    return MetricResult(
        tool=metric.tool,
        metric=metric.id,
        parameters=parameters,
        as_of=as_of,
        data_from=coverage.oldest,
        data_through=coverage.newest,
        not_covered=coverage.missing(*_asked_span(metric, as_of, size, dates)) + later,
        security=security,
        columns=columns,
        csv=_csv(columns, rows),
        row_count=len(rows),
        total_rows=total,
        next=following,
        sql=sql,
        method=metric.method,
        caveats=list(metric.caveats),
        provenance=_provenance(
            manifest, metric.model, SECURITY_MODELS if security else ()
        ),
    )


def measure_by_entity(
    root: Path, metric_id: str, measure: str, as_of: datetime, days: int
) -> dict[str, Any]:
    """run_metric's value of one measure for every entity with a row in the window,
    in one read of the mart. None: no line has a value, or several entities report
    the name. An entity that is not here has no rows."""
    metric = load_metrics()[metric_id]
    if measure not in metric.measures:
        raise ValueError(f"{metric_id} has no measure {measure}")
    if metric.window.kind != "days" or not 0 < days <= metric.window.maximum:
        raise ValueError(f"days must be 1 to {metric.window.maximum}")
    _, path = _open(root, [metric])
    source, where, args = _windowed(metric, f"marts.{_q(metric.model)}", as_of, days)
    measure_args: list[Any] = []
    value = _measure(metric.measures[measure], measure_args, metric.time_column)
    if metric.single_value_of is not None:
        several = f"count(DISTINCT {_q(metric.single_value_of)}) > 1"
        value = f"CASE WHEN NOT {several} THEN {value} END"
    entity = _q(metric.entity.column)
    sql = (
        f"SELECT {entity}, {value} FROM {source} "  # noqa: S608
        f"WHERE {' AND '.join(where)} GROUP BY {entity}"
    )
    with duckdb.connect(str(path), read_only=True) as connection:
        return dict(connection.execute(sql, [*measure_args, *args]).fetchall())


# Screens ---------------------------------------------------------------------


class ScreenMeasure(Strict):
    measure: str = Field(description="A measure from the list, as metric.measure.")
    days: int | None = Field(
        default=None, description="Trailing days before as_of (default 90)."
    )


class ScreenCondition(ScreenMeasure):
    op: Operator
    value: float = Field(strict=True, allow_inf_nan=False)


class ScreenRank(ScreenMeasure):
    order: Literal["highest", "lowest"] = "highest"


class ScreenResult(Strict):
    tool: str
    parameters: dict[str, Any]
    as_of: AwareDatetime
    considered: int = Field(
        description="Symbols with at least one row, inside the window and known at "
        "as_of, in any metric the screen read: passed + failed + left out."
    )
    passed: int
    failed: int
    left_out: dict[str, int] = Field(
        description="Symbols neither passed nor failed. missing_value: a measure the "
        "screen needs has no value or an incomplete one. not_one_stock: the text is "
        "not a ticker, or several issuers report it."
    )
    missing_by_measure: dict[str, int] = Field(
        description="Of missing_value, how many symbols lack each measure."
    )
    newest_row: dict[str, AwareDatetime | None] = Field(
        description="When the newest row each metric read became available. Much "
        "earlier than as_of means the window is mostly empty; null, no rows."
    )
    not_covered: dict[str, list[str]] = Field(
        description="Per metric and window, what was asked about and the data does "
        "not hold. Say it with the answer."
    )
    columns: list[str]
    csv: str
    row_count: int
    next: str | None = Field(
        default=None, description="What this answer leaves out, when it is cut."
    )
    sql: str
    method: dict[str, str]
    caveats: dict[str, list[str]]
    provenance: list[BuildProvenance]
    result_id: str | None = None


SCREEN_METHOD = (
    "Each measure is worked out per symbol over its own trailing window from rows "
    "available by as_of. A symbol passes when every condition holds. One missing a "
    "value for any condition or the ranking is left out, never passed; a sum with a "
    "line that has no value is missing. Symbols are matched between metrics as text."
)


def screen_measures() -> dict[str, str]:
    """Every measure a screen may use, with its description."""
    return {
        f"{metric.id}.{name}": measure.description
        for metric in load_metrics().values()
        if metric.screen
        for name, measure in metric.measures.items()
    }


def _asked(item: ScreenMeasure) -> tuple[Metric, str, int]:
    if item.measure not in screen_measures():
        raise ValueError(
            f"{item.measure!r} is not a measure a screen may use; choose from "
            + ", ".join(screen_measures())
        )
    metric_id, _, name = item.measure.partition(".")
    metric = load_metrics()[metric_id]
    days = metric.window.default if item.days is None else item.days
    if not 0 < days <= metric.window.maximum:
        raise ValueError(f"days must be 1 to {metric.window.maximum}")
    return metric, name, days


def _label(item: ScreenMeasure) -> str:
    metric, name, days = _asked(item)
    return f"{metric.id}.{name}_{days}d"


def _screened(measure: Measure, args: list[Any], time_column: str) -> str:
    """A measure that is null unless every line behind it has a value."""
    value = _measure(measure, args, time_column)
    if measure.column is None or measure.agg in SPANNED:
        return value
    if measure.agg == "sum":  # every line has a value and none matched `when`
        value = f"coalesce({value}, 0)"
    return f"CASE WHEN count(*) = count({_q(measure.column)}) THEN {value} END"


def _screen_part(
    metric: Metric, schema: str, as_of: datetime, days: int, names: list[str], n: int
) -> tuple[str, list[Any]]:
    """One metric over one window for every symbol: its measures, whether the
    symbol is one stock, and the newest row's time."""
    table = f"{_q(schema)}.{_q(metric.model)}"
    source, where, args = _windowed(metric, table, as_of, days)
    symbol = _q(metric.entity.column)
    measure_args: list[Any] = []
    select = [f"{symbol} AS symbol"]
    for name in names:
        value = _screened(metric.measures[name], measure_args, metric.time_column)
        select.append(f"{value} AS {_q(f'{metric.id}.{name}_{days}d')}")
    one = f"regexp_full_match({symbol}, ?)"
    measure_args.append(metric.entity.pattern)
    if metric.single_value_of is not None:
        one += f" AND count(DISTINCT {_q(metric.single_value_of)}) = 1"
    select += [f"{one} AS one{n}", f"max({_q(metric.time_column)}) AS newest{n}"]
    sql = (
        f"SELECT {', '.join(select)} FROM {source} "  # noqa: S608
        f"WHERE {' AND '.join(where)} GROUP BY {symbol}"
    )
    return sql, [*measure_args, *args]


def compile_screen(
    schema: str,
    conditions: tuple[ScreenCondition, ...],
    rank_by: ScreenRank | None,
    as_of: datetime,
) -> tuple[str, list[Any], list[str], list[tuple[Metric, int]]]:
    """The SQL, its bound values, the measure columns and the metrics read.

    Every considered symbol comes back with its outcome, so the counts and the
    rows are one query's.
    """
    asked = [*conditions, *([rank_by] if rank_by else [])]
    if not asked:
        raise ValueError("Give at least one condition, or a measure to rank by")
    wanted: dict[tuple[str, int], list[str]] = {}
    for item in asked:
        metric, name, days = _asked(item)
        names = wanted.setdefault((metric.id, days), [])
        if name not in names:
            names.append(name)
    read = [(load_metrics()[metric_id], days) for metric_id, days in wanted]
    parts, args = [], []
    for n, ((metric, days), names) in enumerate(
        zip(read, wanted.values(), strict=True)
    ):
        sql, part_args = _screen_part(metric, schema, as_of, days, names, n)
        parts.append(f"part{n} AS ({sql})")
        args += part_args
    labels = list(dict.fromkeys(_label(item) for item in asked))
    numbers = range(len(parts))
    joined = " FULL JOIN ".join(
        f"part{n}" + (" USING (symbol)" if n else "") for n in numbers
    )
    one = " AND ".join(f"coalesce(one{n}, true)" for n in numbers)
    present = " AND ".join(f"{_q(label)} IS NOT NULL" for label in labels)
    holds = " AND ".join(f"{_q(_label(c))} {c.op} ?" for c in conditions) or "true"
    args += [c.value for c in conditions]
    order = "symbol"
    if rank_by is not None:
        way = "DESC" if rank_by.order == "highest" else "ASC"
        order = f"{_q(_label(rank_by))} {way} NULLS LAST, symbol"
    columns = [*(_q(label) for label in labels), *(f"newest{n}" for n in numbers)]
    sql = (
        f"WITH {', '.join(parts)} SELECT symbol, {', '.join(columns)}, "  # noqa: S608
        f"CASE WHEN symbol IS NULL OR NOT ({one}) THEN 'not_one_stock' "
        f"WHEN NOT ({present}) THEN 'missing_value' WHEN {holds} THEN 'passed' "
        f"ELSE 'failed' END AS outcome FROM {joined} ORDER BY {order}"
    )
    return sql, args, labels, read


def run_screen(
    root: Path,
    conditions: tuple[ScreenCondition, ...],
    rank_by: ScreenRank | None,
    as_of: datetime,
    limit: int | None = None,
) -> ScreenResult:
    rows_wanted = SCREEN_DEFAULT_ROWS if limit is None else limit
    if not 0 < rows_wanted <= SCREEN_MAX_ROWS:
        raise ValueError(f"limit must be 1 to {SCREEN_MAX_ROWS}")
    sql, args, labels, read = compile_screen("marts", conditions, rank_by, as_of)
    metrics = list({metric.id: metric for metric, _ in read}.values())
    manifest, path = _open(root, metrics)
    with duckdb.connect(str(path), read_only=True) as connection:
        rows = connection.execute(sql, args).fetchall()
        gaps = {
            f"{metric.id}_{days}d": _coverage(connection, metric, as_of).missing(
                *_asked_span(metric, as_of, days, None)
            )
            for metric, days in read
        }
    outcomes = Counter(row[-1] for row in rows)
    unknown = [row for row in rows if row[-1] == "missing_value"]
    passed = [row[: 1 + len(labels)] for row in rows if row[-1] == "passed"]
    shown = passed[:rows_wanted]
    columns = ["symbol", *labels]
    newest = {
        f"{metric.id}_{days}d": max(
            (row[1 + len(labels) + n] for row in rows if row[1 + len(labels) + n]),
            default=None,
        )
        for n, (metric, days) in enumerate(read)
    }
    return ScreenResult(
        tool="screen_stocks",
        parameters={
            "conditions": [c.model_dump(mode="json") for c in conditions],
            "rank_by": rank_by.model_dump(mode="json") if rank_by else None,
            "limit": rows_wanted,
        },
        as_of=as_of,
        considered=len(rows),
        passed=len(passed),
        failed=outcomes["failed"],
        left_out={k: outcomes[k] for k in ("missing_value", "not_one_stock")},
        missing_by_measure={
            label: sum(row[1 + i] is None for row in unknown)
            for i, label in enumerate(labels)
        },
        newest_row=newest,
        not_covered={window: notes for window, notes in gaps.items() if notes},
        columns=columns,
        csv=_csv(columns, shown),
        row_count=len(shown),
        next=(
            f"Only the first {len(shown)} of {len(passed)} symbols that passed are "
            f"shown. Raise limit (at most {SCREEN_MAX_ROWS}) or add a condition."
            if len(passed) > len(shown)
            else None
        ),
        sql=sql,
        method={"screen": SCREEN_METHOD} | {m.id: m.method for m in metrics},
        caveats={m.id: list(m.caveats) for m in metrics},
        provenance=[
            _provenance(manifest, model)
            for model in dict.fromkeys(m.model for m in metrics)
        ],
    )
