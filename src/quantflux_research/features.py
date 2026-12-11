"""Point-in-time features for the backtester.

A feature answers "what was this symbol's value, as known at the close of this
day?" It may read only rows available by then: bars up to and including that
day's close, and warehouse rows whose available_at is at or before 4 pm New
York time that day. A feature that cannot answer returns None, and the symbol
is skipped that day rather than guessed.
"""

from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

EXCHANGE = ZoneInfo("America/New_York")
CLOSE = time(16, 0)


def close_of(day: date) -> datetime:
    """The moment a day's closing bar is known."""
    return datetime.combine(day, CLOSE, tzinfo=EXCHANGE)


@dataclass(frozen=True)
class Bar:
    day: date
    close: float
    half_spread_bps: float | None = None


class Bars:
    """Daily closes per symbol, adjusted for splits and dividends."""

    def __init__(self, series: dict[str, list[Bar]]) -> None:
        self._bars: dict[str, list[Bar]] = {}
        self._days: dict[str, list[date]] = {}
        for symbol, bars in series.items():
            ordered = sorted(bars, key=lambda b: b.day)
            days = [b.day for b in ordered]
            if len(set(days)) != len(days):
                raise ValueError(f"{symbol} has two bars for one day")
            if any(not b.close > 0 for b in ordered):
                raise ValueError(f"{symbol} has a close that is not positive")
            self._bars[symbol] = ordered
            self._days[symbol] = days

    def symbols(self) -> set[str]:
        return set(self._bars)

    def days(self, symbol: str) -> list[date]:
        return self._days.get(symbol, [])

    def upto(self, symbol: str, day: date) -> list[Bar]:
        """Every bar known at the close of `day`."""
        bars = self._bars.get(symbol, [])
        return bars[: bisect_right(self._days.get(symbol, []), day)]

    def on(self, symbol: str, day: date) -> Bar | None:
        known = self.upto(symbol, day)
        return known[-1] if known and known[-1].day == day else None

    def until(self, day: date) -> "Bars":
        """Only the bars known at the close of `day`, as if later ones never came."""
        return Bars({s: self.upto(s, day) for s in self._bars})

    def last_day(self, symbol: str) -> date | None:
        days = self._days.get(symbol)
        return days[-1] if days else None


Feature = Callable[[str, date], float | None]


class FeatureContext(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    bars: Bars
    lake: Path | None = None


class MomentumParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    lookback_days: int = Field(gt=1, le=2520)
    skip_days: int = Field(default=0, ge=0)


def momentum(context: FeatureContext, params: dict[str, Any]) -> Feature:
    """Total return from `lookback_days` to `skip_days` trading days before the day."""
    p = MomentumParams.model_validate(params)
    if p.skip_days >= p.lookback_days:
        raise ValueError("skip_days must be shorter than lookback_days")

    def value(symbol: str, day: date) -> float | None:
        known = context.bars.upto(symbol, day)
        if len(known) <= p.lookback_days or known[-1].day != day:
            return None
        end = known[-1 - p.skip_days].close
        start = known[-1 - p.lookback_days].close
        return end / start - 1

    return value


class InsiderParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    days: int = Field(gt=0, le=730)
    measure: str = "net_value"


def insider_flow(context: FeatureContext, params: dict[str, Any]) -> Feature:
    """A measure of get_insider_activity's metric, as known at the day's close."""
    from quantflux_research.query import run_metric

    p = InsiderParams.model_validate(params)
    if context.lake is None:
        raise ValueError("The insider feature reads the warehouse; no lake is set")
    lake = context.lake

    def value(symbol: str, day: date) -> float | None:
        result = run_metric(lake, "insider_activity", symbol, close_of(day), p.days)
        if p.measure not in result.columns:
            raise ValueError(f"insider_activity has no measure {p.measure}")
        lines = result.csv.splitlines()
        cell = lines[1].split(",")[result.columns.index(p.measure)]
        return float(cell) if cell else 0.0

    return value


FEATURES: dict[str, Callable[[FeatureContext, dict[str, Any]], Feature]] = {
    "momentum": momentum,
    "insider_flow": insider_flow,
}
