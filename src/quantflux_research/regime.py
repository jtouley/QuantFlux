"""Calm or stressed, from FRED stress gauges, as of a cutoff.

Each component is the latest observation in the newest snapshot retrieved by
the cutoff, ranked against its own trailing history. Realized volatility from
price bars is not included yet: no bar source is loaded.
"""

from datetime import datetime, timedelta
from decimal import Decimal
from importlib.resources import files
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl

from quantflux_research.fred import latest_series, read_series

EXCHANGE_TIME = ZoneInfo("America/New_York")


class Component(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_id: str
    max_staleness_days: int = Field(gt=0)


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
    series_id: str
    observation_date: str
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
    text = files("quantflux_research").joinpath("semantic/regime.yaml").read_text()
    return RegimeRule.model_validate(yaml.safe_load(text))


def query_regime(
    root: Path, as_of: datetime, now: datetime, rule: RegimeRule
) -> RegimeResult:
    if as_of.utcoffset() is None:
        raise ValueError("as_of requires an explicit timezone")
    if as_of > now + timedelta(seconds=5):
        raise ValueError("as_of is in the future")
    if rule.stressed_when_at_least > len(rule.components):
        raise ValueError("The regime rule needs more stressed components than it has")
    as_of_date = as_of.astimezone(EXCHANGE_TIME).date()
    readings = []
    for component in rule.components:
        snapshot = latest_series(root, component.source_id, as_of)
        if snapshot is None:
            raise ValueError(f"No {component.source_id} snapshot by as_of. Refresh it.")
        age = as_of - snapshot.retrieved_at
        if age > timedelta(hours=rule.max_snapshot_age_hours):
            raise ValueError(f"{component.source_id} snapshot is too old. Refresh it.")
        series = read_series(root, snapshot)
        if not series:
            raise ValueError(f"{component.source_id} has no observations")
        observed, value = series[-1]
        if (as_of_date - observed).days > component.max_staleness_days:
            raise ValueError(f"{component.source_id} latest observation is stale")
        start = observed - timedelta(days=rule.lookback_days)
        history = [v for day, v in series if start <= day <= observed]
        if len(history) < rule.min_history:
            raise ValueError(f"{component.source_id} has too little history")
        percentile = Decimal(sum(v <= value for v in history)) / len(history) * 100
        readings.append(
            Reading(
                source_id=component.source_id,
                series_id=snapshot.series_id,
                observation_date=observed.isoformat(),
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
        method="Each component's latest observation, from the newest snapshot "
        "retrieved by as_of, ranked within its trailing lookback. Stressed when "
        "enough components reach the stress percentile. Excludes realized "
        "volatility from price bars, which are not loaded yet.",
    )
