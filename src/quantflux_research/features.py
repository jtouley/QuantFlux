"""Point-in-time features for the backtester.

A feature answers "what was this symbol's value, as known at the close of this
day?" It may read only rows available by then: bars up to and including that
day's close, and warehouse rows whose available_at is at or before 4 pm New
York time that day. A feature that cannot answer returns None, and the symbol
is skipped that day rather than guessed.
"""

import math
import statistics
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time
from itertools import pairwise
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from quantflux_research.calendar import EXCHANGE

CLOSE = time(16, 0)


def close_of(day: date) -> datetime:
    """The moment a day's closing bar is known."""
    return datetime.combine(day, CLOSE, tzinfo=EXCHANGE)


@dataclass(frozen=True)
class Bar:
    day: date
    close: float
    # As traded that day, and the median dollars traded a day over 63 bars: what
    # the trading-cost table reads. None is not known.
    raw_close: float | None = None
    raw_high: float | None = None
    raw_low: float | None = None
    dollar_volume: float | None = None
    # The first day of the unbroken series the bar is in (fct_daily_bars): between
    # closes of two series there is no known return.
    series: date | None = None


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

    def _count(self, symbol: str, day: date) -> int:
        """How many of a symbol's bars are known at the close of `day`."""
        return bisect_right(self._days.get(symbol, ()), day)

    def upto(self, symbol: str, day: date) -> list[Bar]:
        """Every bar known at the close of `day`."""
        return self._bars.get(symbol, [])[: self._count(symbol, day)]

    def tail(self, symbol: str, day: date, count: int) -> list[Bar]:
        """The last `count` bars known at the close of `day` (fewer if that is
        all there are), without copying the history before them. They are of one
        series, so a return between any two of them is known."""
        end = self._count(symbol, day)
        found = self._bars.get(symbol, [])[max(0, end - count) : end]
        if found and found[0].series != found[-1].series:
            return [bar for bar in found if bar.series == found[-1].series]
        return found

    def asof(self, symbol: str, day: date) -> Bar | None:
        """The newest bar known at the close of `day`, which may be older."""
        end = self._count(symbol, day)
        return self._bars[symbol][end - 1] if end else None

    def on(self, symbol: str, day: date) -> Bar | None:
        bar = self.asof(symbol, day)
        return bar if bar is not None and bar.day == day else None

    def until(self, day: date) -> "Bars":
        """Only the bars known at the close of `day`, as if later ones never came."""
        cut = Bars({})
        for symbol, bars in self._bars.items():
            end = self._count(symbol, day)
            # Slices of series this object already sorted and checked.
            cut._bars[symbol] = bars[:end]
            cut._days[symbol] = self._days[symbol][:end]
        return cut

    def series_end(self, symbol: str, day: date) -> date | None:
        """The last day of the series the newest bar at `day` is in, which may be
        later than `day`: a holder then knows no return after it."""
        held = self.asof(symbol, day)
        if held is None:
            return None
        return max(b.day for b in self._bars[symbol] if b.series == held.series)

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
        known = context.bars.tail(symbol, day, p.lookback_days + 1)
        if len(known) <= p.lookback_days or known[-1].day != day:
            return None
        end = known[-1 - p.skip_days].close
        start = known[-1 - p.lookback_days].close
        return end / start - 1

    return value


class DaysParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    days: int = Field(gt=1, le=2520)


def _window(context: FeatureContext, symbol: str, day: date, count: int) -> list[Bar]:
    """The last `count` bars ending on `day`, or nothing until all of them exist."""
    known = context.bars.tail(symbol, day, count)
    if len(known) < count or known[-1].day != day:
        return []
    return known


def reversal(context: FeatureContext, params: dict[str, Any]) -> Feature:
    """The negative of the return over the last `days` trading days, so recent
    losers rank high."""
    p = DaysParams.model_validate(params)

    def value(symbol: str, day: date) -> float | None:
        known = _window(context, symbol, day, p.days + 1)
        return -(known[-1].close / known[0].close - 1) if known else None

    return value


def volatility(context: FeatureContext, params: dict[str, Any]) -> Feature:
    """The negative of realised volatility: the sample standard deviation of the
    last `days` daily returns, annualised, so quiet names rank high."""
    p = DaysParams.model_validate(params)

    def value(symbol: str, day: date) -> float | None:
        known = _window(context, symbol, day, p.days + 1)
        if not known:
            return None
        returns = [b.close / a.close - 1 for a, b in pairwise(known)]
        return -statistics.stdev(returns) * math.sqrt(252)

    return value


def distance_from_high(context: FeatureContext, params: dict[str, Any]) -> Feature:
    """The close over the highest close of the last `days` bars, this day's
    included: 1 at a new high, lower the further below it."""
    p = DaysParams.model_validate(params)

    def value(symbol: str, day: date) -> float | None:
        known = _window(context, symbol, day, p.days)
        return known[-1].close / max(b.close for b in known) if known else None

    return value


class InsiderParams(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    days: int = Field(gt=0, le=730)
    measure: str = "net_value"


def insider_flow(context: FeatureContext, params: dict[str, Any]) -> Feature:
    """A measure of get_insider_activity's metric, as known at the day's close.

    No trade in the window is a flow of zero. Trades none of which has the measure
    (no price reported), or a symbol several issuers report, have no value.
    """
    from quantflux_research.query import measure_by_entity

    p = InsiderParams.model_validate(params)
    if context.lake is None:
        raise ValueError("The insider feature reads the warehouse; no lake is set")
    lake = context.lake
    known: dict[date, dict[str, Any]] = {}  # one read of the mart a day

    def value(symbol: str, day: date) -> float | None:
        if day not in known:
            known[day] = measure_by_entity(
                lake, "insider_activity", p.measure, close_of(day), p.days
            )
        found = known[day].get(symbol, 0.0)
        return None if found is None else float(found)

    return value


FEATURES: dict[str, Callable[[FeatureContext, dict[str, Any]], Feature]] = {
    "momentum": momentum,
    "reversal": reversal,
    "volatility": volatility,
    "distance_from_high": distance_from_high,
    "insider_flow": insider_flow,
}
PARAMS: dict[str, type[BaseModel]] = {
    "momentum": MomentumParams,
    "reversal": DaysParams,
    "volatility": DaysParams,
    "distance_from_high": DaysParams,
    "insider_flow": InsiderParams,
}


def check_known(name: str) -> None:
    if name not in FEATURES:
        raise ValueError(f"Unknown feature {name}; there are {', '.join(FEATURES)}")


def feature_list() -> str:
    """Each feature with its parameters and what it measures, one a line."""
    lines = []
    for name, model in PARAMS.items():
        wanted = [
            key if field.is_required() else f"{key}={field.default}"
            for key, field in model.model_fields.items()
        ]
        about = " ".join((FEATURES[name].__doc__ or "").split("\n\n")[0].split())
        lines.append(f"- {name}({', '.join(wanted)}): {about}")
    return "\n".join(lines)
