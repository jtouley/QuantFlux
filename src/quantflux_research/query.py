"""Compile named research tools to SQL from reviewed semantic metrics.

Each semantic/metrics/<id>.yaml names one mart, the entity a caller asks about,
a point-in-time window, fixed filters, the dimensions a caller may group by,
and the measures. Every column is checked against the mart's contract when the
metric loads. Callers pass only values (an entity, an as-of time, a window
size, dimensions from the list); values are bound as parameters, never spliced
into SQL. The answer carries the CSV, the SQL that ran, the method line, the
metric's caveats and the build's provenance down to each raw file's hash.
"""

import csv
import io
import re
from datetime import date, datetime
from decimal import Decimal
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal

import duckdb
import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from quantflux_research.build import BuildManifest, file_sha256, latest_build
from quantflux_research.contracts import Contract, load_contracts
from quantflux_research.quality import QualityResult
from quantflux_research.registry import load_catalog
from quantflux_research.sec_datasets import DatasetFile
from quantflux_research.vendor_json import JsonFile

NUMERIC = re.compile(r"^(BIGINT|DOUBLE|DECIMAL\([0-9, ]+\))$")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Condition(Strict):
    column: str
    op: Literal["=", "!=", "<", ">", "<=", ">="]
    value: bool | int | float | str


class Measure(Strict):
    """One aggregate. pooled_mean and pooled_stderr combine rows that each hold
    a sum (`column`), a sum of squares (`squares`) and a count (`count`), as a
    derived-output mart stores them, into the mean and its standard error."""

    agg: Literal[
        "count", "count_distinct", "sum", "min", "max", "pooled_mean", "pooled_stderr"
    ]
    column: str | None = None
    count: str | None = None
    squares: str | None = None
    when: Condition | None = None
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
        if pooled and self.when is not None:
            raise ValueError("a pooled measure takes no when")
        return self

    def columns(self) -> list[str]:
        return [c for c in (self.column, self.count, self.squares) if c is not None]


class Entity(Strict):
    column: str
    parameter: str = Field(pattern=r"^[a-z][a-z_]*$")
    pattern: str


class Window(Strict):
    kind: Literal["days", "periods"]
    column: str | None = None
    default: int = Field(gt=0)
    maximum: int = Field(gt=0)

    @model_validator(mode="after")
    def consistent(self) -> "Window":
        if (self.kind == "periods") != (self.column is not None):
            raise ValueError(
                "A periods window names its period column; a days window does not"
            )
        if self.default > self.maximum:
            raise ValueError("The default window exceeds the maximum")
        return self


class Metric(Strict):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    tool: str = Field(pattern=r"^get_[a-z_]+$")
    description: str = Field(min_length=1)
    model: str
    time_column: str
    entity: Entity
    window: Window
    filters: tuple[Condition, ...] = ()
    dimensions: tuple[str, ...] = ()
    measures: dict[str, Measure] = Field(min_length=1)
    compare_previous: tuple[str, ...] = ()
    method: str = Field(min_length=1)
    caveats: tuple[str, ...] = ()

    def check(self, contract: Contract) -> None:
        """Every named column exists in the mart, with a type its use needs."""

        def column(name: str) -> str:
            return contract.column(name).physicalType

        if column(self.time_column) != "TIMESTAMP WITH TIME ZONE":
            raise ValueError(f"{self.id}: the time column must be a timestamp")
        column(self.entity.column)
        if self.window.column is not None:
            column(self.window.column)
        for condition in self.filters:
            column(condition.column)
        for dimension in self.dimensions:
            column(dimension)
        for name, measure in self.measures.items():
            for used in measure.columns():
                kind = column(used)
                if measure.agg not in (
                    "count_distinct",
                    "min",
                    "max",
                ) and not NUMERIC.match(kind):
                    raise ValueError(f"{self.id}.{name}: only numbers are summed")
            if measure.when is not None:
                column(measure.when.column)
        unknown = set(self.compare_previous) - set(self.measures)
        if unknown or (self.compare_previous and self.window.kind != "periods"):
            raise ValueError(f"{self.id}: compare_previous needs period measures")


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
        check_licence(contracts[metric.model].model_name)
        metrics[metric.id] = metric
    return metrics


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _condition(condition: Condition, args: list[Any]) -> str:
    args.append(condition.value)
    return f"{_q(condition.column)} {condition.op} ?"


def _measure(measure: Measure, args: list[Any]) -> str:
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


def compile_metric(
    metric: Metric,
    schema: str,
    entity: str,
    as_of: datetime,
    window: int,
    group_by: tuple[str, ...],
) -> tuple[str, list[Any]]:
    """The SQL and its bound values for one question."""
    if not re.fullmatch(metric.entity.pattern, entity):
        raise ValueError(f"{metric.entity.parameter} is not in the expected form")
    if not 0 < window <= metric.window.maximum:
        raise ValueError(f"window must be 1 to {metric.window.maximum}")
    unknown = set(group_by) - set(metric.dimensions)
    if unknown or len(set(group_by)) != len(group_by):
        raise ValueError(
            f"group_by takes distinct values from {list(metric.dimensions)}"
        )
    if as_of.tzinfo is None:
        raise ValueError("as_of needs a time zone")

    table = f"{_q(schema)}.{_q(metric.model)}"
    args: list[Any] = []
    known = [f"{_q(metric.entity.column)} = ?", f"{_q(metric.time_column)} <= ?"]
    args += [entity, as_of]
    for condition in metric.filters:
        known.append(_condition(condition, args))
    where = list(known)
    keys = list(group_by)
    if metric.window.kind == "days":
        where.append(f"{_q(metric.time_column)} > ? - to_days(CAST(? AS INTEGER))")
        args += [as_of, window]
    else:
        period = _q(metric.window.column or "")
        inner_args = list(args)
        where.append(
            f"{period} IN (SELECT DISTINCT {period} FROM {table} "
            f"WHERE {' AND '.join(known)} ORDER BY {period} DESC LIMIT ?)"
        )
        args += [*inner_args, window]
        keys.insert(0, metric.window.column or "")
    measure_args: list[Any] = []
    measures = [
        f"{_measure(m, measure_args)} AS {_q(name)}"
        for name, m in metric.measures.items()
    ]
    select = [*(_q(k) for k in keys), *measures]
    sql = f"SELECT {', '.join(select)} FROM {table} WHERE {' AND '.join(where)}"  # noqa: S608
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
    sources: dict[str, list[DatasetFile | JsonFile]]
    quality_warnings: list[QualityResult] = Field(
        default_factory=list,
        description="Quality rules on this model or its inputs that did not pass "
        "in this build (warnings; an error rule that fails stops the build).",
    )


class MetricResult(Strict):
    tool: str
    metric: str
    parameters: dict[str, Any]
    as_of: AwareDatetime
    columns: list[str]
    csv: str
    row_count: int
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
        return text.rstrip("0").rstrip(".") if "." in text else text
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


def _with_changes(
    metric: Metric, columns: list[str], rows: list[tuple[Any, ...]]
) -> tuple[list[str], list[tuple[Any, ...]]]:
    if not metric.compare_previous:
        return columns, rows
    index = [columns.index(name) for name in metric.compare_previous]
    out = []
    for i, row in enumerate(rows):
        previous = rows[i - 1] if i else None
        changes = tuple(
            None
            if previous is None or row[j] is None or previous[j] is None
            else row[j] - previous[j]
            for j in index
        )
        out.append((*row, *changes))
    return [*columns, *(f"{n}_change" for n in metric.compare_previous)], out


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


def run_metric(
    root: Path,
    metric_id: str,
    entity: str,
    as_of: datetime,
    window: int | None = None,
    group_by: tuple[str, ...] = (),
) -> MetricResult:
    metric = load_metrics()[metric_id]
    found = latest_build(root)
    if found is None:
        raise ValueError("No warehouse has been built; run quantflux-build")
    manifest, path = found
    _check_warehouse(manifest, path)
    size = window or metric.window.default
    sql, args = compile_metric(metric, "marts", entity, as_of, size, group_by)
    with duckdb.connect(str(path), read_only=True) as connection:
        cursor = connection.execute(sql, args)
        columns = [d[0] for d in cursor.description]
        rows = cursor.fetchall()
    columns, rows = _with_changes(metric, columns, rows)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    writer.writerows([_cell(v) for v in row] for row in rows)
    contract = load_contracts()[metric.model]
    sources = upstream_sources(metric.model)
    return MetricResult(
        tool=metric.tool,
        metric=metric.id,
        parameters={
            metric.entity.parameter: entity,
            metric.window.kind: size,
            "group_by": list(group_by),
        },
        as_of=as_of,
        columns=columns,
        csv=buffer.getvalue(),
        row_count=len(rows),
        sql=sql,
        method=metric.method,
        caveats=list(metric.caveats),
        provenance=BuildProvenance(
            build_id=manifest.build_id,
            built_at=manifest.built_at,
            warehouse_sha256=manifest.warehouse_sha256,
            model=metric.model,
            model_contract_version=contract.version,
            sources={s: manifest.inputs.get(s, []) for s in sources},
            quality_warnings=manifest.quality_for(
                {c.id for c in upstream_contracts(metric.model)}
            ),
        ),
    )
