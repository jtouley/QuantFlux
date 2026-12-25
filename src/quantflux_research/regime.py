"""Calm or stressed, from the OFR Financial Stress Index, as of a cutoff.

Each component is the latest day in the newest load retrieved by the cutoff,
ranked against its own trailing history. What the publisher corrected, or the owner
set aside, after the cutoff is therefore never read.

A label is a limit on risk, not a tested signal (hard rule 10).
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal

import yaml
from covenant.lake.store import Load, held_at
from covenant.lake.typed import typed
from covenant.quality import relation
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl

from quantflux_research.calendar import EXCHANGE, sessions
from quantflux_research.project import context, project
from quantflux_research.registry import load_catalog


class Component(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str
    column: str  # the contract's column that is ranked
    # Whole NYSE sessions after the latest day and before the day asked about.
    max_sessions_behind: int = Field(ge=0)


class RegimeRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    lookback_days: int = Field(gt=0)
    min_history: int = Field(gt=1)
    max_snapshot_age_hours: int = Field(gt=0)
    stress_percentile: Decimal = Field(gt=0, le=100)
    stressed_when_at_least: int = Field(gt=0)
    components: tuple[Component, ...] = Field(min_length=1)


class Reading(BaseModel):
    source_id: str
    column: str
    observation_date: str
    sessions_behind: int
    value: Decimal
    percentile: Decimal
    history: int
    stressed: bool
    source_url: HttpUrl
    retrieved_at: AwareDatetime
    raw_sha256: str
    dataset_version: str


class RegimeResult(BaseModel):
    state: Literal["calm", "stressed"]
    as_of: AwareDatetime
    stressed_components: int
    components: list[Reading]
    rule: RegimeRule
    method: str
    result_id: str | None = None


def load_rule() -> RegimeRule:
    text = (project().root / "semantic/regime.yaml").read_text()
    return RegimeRule.model_validate(yaml.safe_load(text))


def series(root: Path, entry: Load, component: Component) -> list[tuple[date, Decimal]]:
    """The component's column of an accepted load by day, in day order, read from the
    same typed table its contract was judged on (catalog: `judged: true`)."""
    given = context(load_catalog()[component.source_id], root)
    (table,) = given.tables
    (key,), column = table.key, table.column(component.column)
    with typed(given, entry) as con:
        rows = con.execute(
            f"select {key.name}, {column.name} from {relation(table)} order by 1"
        ).fetchall()
    return [(day, Decimal(str(value))) for day, value in rows]


def _sessions_behind(observed: date, today: date) -> int:
    """Sessions the reading has missed. Weekends and closures are not counted, so a
    long weekend does not make it stale and a quiet week does not hide that it is."""
    if observed >= today:
        raise ValueError(f"The latest day, {observed}, is not before {today}")
    return len(sessions(observed + timedelta(days=1), today - timedelta(days=1)))


def query_regime(
    root: Path, as_of: datetime, now: datetime, rule: RegimeRule
) -> RegimeResult:
    if as_of.utcoffset() is None:
        raise ValueError("as_of requires an explicit timezone")
    if as_of > now + timedelta(seconds=5):
        raise ValueError("as_of is in the future")
    if rule.stressed_when_at_least > len(rule.components):
        raise ValueError("The regime rule needs more stressed components than it has")
    as_of_date = as_of.astimezone(EXCHANGE).date()
    readings = []
    for component in rule.components:
        snapshot = held_at(root, component.source_id, as_of)
        if snapshot is None:
            raise ValueError(f"No {component.source_id} snapshot by as_of. Refresh it.")
        age = as_of - snapshot.retrieved_at
        if age > timedelta(hours=rule.max_snapshot_age_hours):
            raise ValueError(f"{component.source_id} snapshot is too old. Refresh it.")
        values = series(root, snapshot, component)
        observed, value = values[-1]
        behind = _sessions_behind(observed, as_of_date)
        if behind > component.max_sessions_behind:
            raise ValueError(
                f"{component.source_id} latest day, {observed}, is stale: "
                f"{behind} sessions have ended since"
            )
        start = observed - timedelta(days=rule.lookback_days)
        history = [v for day, v in values if start <= day <= observed]
        if len(history) < rule.min_history:
            raise ValueError(f"{component.source_id} has too little history")
        percentile = Decimal(sum(v <= value for v in history)) / len(history) * 100
        readings.append(
            Reading(
                source_id=component.source_id,
                column=component.column,
                observation_date=observed.isoformat(),
                sessions_behind=behind,
                value=value,
                percentile=percentile.quantize(Decimal("0.1")),
                history=len(history),
                stressed=percentile >= rule.stress_percentile,
                source_url=snapshot.source_url,
                retrieved_at=snapshot.retrieved_at,
                raw_sha256=snapshot.raw_sha256,
                dataset_version=snapshot.dataset_version,
            )
        )
    stressed = sum(reading.stressed for reading in readings)
    return RegimeResult(
        state="stressed" if stressed >= rule.stressed_when_at_least else "calm",
        as_of=as_of,
        stressed_components=stressed,
        components=readings,
        rule=rule,
        method="Each component's latest day, from the newest snapshot retrieved by "
        "as_of, ranked within its trailing lookback. Stressed when enough "
        "components reach the stress percentile. A limit on risk, not a tested "
        "signal: it is not known to say anything about returns.",
    )
