"""Daily backtests that cannot fool us (the spec's Evaluation section).

- Time splits (train, validation, sealed) are declared in the strategy's
  `research` section. The sealed window is refused until the strategy file's
  SHA-256 is in eval/sealed/SHA256SUMS. A strategy scores once, and so does
  the data: a sealed window that overlaps one any strategy has scored, on a
  universe that shares a symbol with it, is refused.
- Decisions use point-in-time features at a day's close; trades fill at the
  next day's close and pay a half-spread plus slippage on each side.
- The half-spread is a declared assumption by dollar volume (trading_costs.py), at
  three levels. Every score is judged under the one the table names, and the
  report gives all three. A stock whose dollar volume is not known has no cost, so
  it is never picked or bought.
- Realized gains are taxed each year by holding period (FIFO lots), losses
  carried forward; open positions are liquidated and taxed at the end, for the
  strategy and the buy-and-hold benchmark alike.
- Validation is walk-forward by calendar year: each year's variant is the one
  with the best Sharpe before that year, on a history that stops
  `split.embargo_days` trading days short of it. Every variant ever run for the
  strategy, or for any other on overlapping dates, is counted, and the Sharpe
  ratio is deflated for that many trials.
- Intervals are 95% circular block-bootstrap intervals, paired with the
  benchmark for the excess return.
- Every run first recomputes its feature on sampled decision days with later
  bars cut off, and refuses if any value changes (look-ahead bias).
- Shorts run in their own account (short_book.py), at several borrow fees, and are
  judged under the highest. Costs nothing here models (options, crypto) make it
  refuse to run, never run without them.
- A rule traded every so many days is run from every start day and judged on the
  middle one.
"""

import argparse
import hashlib
import json
import math
import os
import random
import re
import statistics
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from covenant.lake.store import publish
from pydantic import BaseModel, ConfigDict, Field, model_validator

from quantflux_research.features import (
    FEATURES,
    Bar,
    Bars,
    FeatureContext,
    check_known,
)
from quantflux_research.looks import counted, overlapping
from quantflux_research.project import lake_root
from quantflux_research.shorting import shorting
from quantflux_research.trading_costs import LEVELS, Level, trading_costs

TRADING_DAYS = 252
BLOCK_DAYS = 21
RESAMPLES = 1000
STRATEGY_ID = r"[a-z][a-z0-9-]{1,63}"
EULER_GAMMA = 0.5772156649015329


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Window(Strict):
    start: date
    end: date

    @model_validator(mode="after")
    def ordered(self) -> "Window":
        if self.end <= self.start:
            raise ValueError("A window ends after it starts")
        return self

    def overlaps(self, start: date, end: date) -> bool:
        return self.start <= end and start <= self.end


class Split(Strict):
    train: Window
    validation: Window
    sealed: Window
    # Trading days left out between the history a variant is chosen on and the
    # window it is then scored on.
    embargo_days: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def in_order(self) -> "Split":
        if (
            not self.train.end
            < self.validation.start
            <= self.validation.end
            < self.sealed.start
        ):
            raise ValueError(
                "train, validation and sealed run in order without overlap"
            )
        return self


class ShortLeg(Strict):
    """One end of the ranking sold short, at equal weight."""

    select: Literal["top", "bottom"]
    count: int = Field(gt=0, le=500)
    # Of the account's equity at each rebalance.
    share: float = Field(gt=0, le=2)


class Signal(Strict):
    feature: str
    params: dict[str, Any] = {}
    select: Literal["top", "bottom"] = "top"
    count: int = Field(gt=0, le=500)
    min_value: float | None = None
    # The share of the account in the long picks: 0 holds shorts alone.
    long_share: float = Field(default=1.0, ge=0, le=1)
    short: tuple[ShortLeg, ...] = Field(default=(), max_length=2)
    # Names whose median dollar volume is lower on a decision day are not ranked.
    min_dollar_volume: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def exposures(self) -> "Signal":
        ends = [leg.select for leg in self.short]
        if len(set(ends)) != len(ends):
            raise ValueError("One short leg for each end of the ranking")
        if not self.short and self.long_share != 1:
            raise ValueError("long_share is for a strategy with short legs")
        if self.long_share + sum(leg.share for leg in self.short) > 2:
            raise ValueError(
                "Long and short shares add to 2 at most: an account needs half of "
                "each position's value to open it"
            )
        return self


Rebalance = Literal["daily", "weekly", "monthly"] | Annotated[int, Field(ge=2, le=63)]


class Costs(Strict):
    slippage_bps: float = Field(ge=5)
    # No longer read: the half-spread is the table's (trading_costs.py). A strategy
    # file that still sets it loads, and its report says it was not used.
    default_half_spread_bps: float | None = Field(default=None, ge=0)


class Taxes(Strict):
    short_term_rate: float = Field(ge=0, lt=1)
    long_term_rate: float = Field(ge=0, lt=1)


class Research(Strict):
    hypothesis: str = Field(min_length=1)
    benchmark: str
    signal: Signal
    grid: tuple[dict[str, Any], ...] = ()
    # Or every so many trading days, which has as many possible start days.
    rebalance: Rebalance
    costs: Costs
    taxes: Taxes
    split: Split
    trials_before: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def known_feature(self) -> "Research":
        check_known(self.signal.feature)
        shorts = any(signal.short for signal in self.variants())
        if shorts and self.rebalance in ("weekly", "monthly"):
            raise ValueError(
                "A strategy with shorts rebalances daily or every so many trading "
                "days, so that every start day can be shown"
            )
        return self

    def variant(self, change: dict[str, Any]) -> Signal:
        """The base signal with one grid entry's changes (params merge)."""
        data = self.signal.model_dump()
        for key, value in change.items():
            if key == "params":
                data["params"] = {**data["params"], **value}
            else:
                data[key] = value
        return Signal.model_validate(data)

    def variants(self) -> list[Signal]:
        return [self.signal, *(self.variant(c) for c in self.grid)]


class StrategyFile(BaseModel):
    """The parts of strategies/<id>.yaml the backtester reads."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    id: str = Field(pattern=f"^{STRATEGY_ID}$")
    asset_classes: frozenset[str]
    universe: frozenset[str] = Field(min_length=1)
    research: Research


def load_strategy(path: Path) -> tuple[StrategyFile, str]:
    """The strategy and the SHA-256 of its file's bytes."""
    if not path.is_file():
        others = sorted(file.stem for file in path.parent.glob("*.yaml"))
        raise ValueError(
            f"No strategy {path.stem} is registered. The owner adds one as a file; "
            f"there are: {', '.join(others) or 'none'}"
        )
    raw = path.read_bytes()
    strategy = StrategyFile.model_validate(yaml.safe_load(raw))
    if path.stem != strategy.id:
        raise ValueError("Strategy filename does not match its id")
    unmodelled = strategy.asset_classes - {"stock", "short"}
    if unmodelled:
        raise ValueError(
            f"Backtests do not model {sorted(unmodelled)} costs yet (option chains), "
            "so they refuse to run"
        )
    shorts = any(signal.short for signal in strategy.research.variants())
    if shorts and "short" not in strategy.asset_classes:
        raise ValueError("A strategy with a short leg names short in asset_classes")
    return strategy, hashlib.sha256(raw).hexdigest()


@dataclass
class Lot:
    opened: date
    fraction: float  # of the position's current value this lot holds
    basis: float


@dataclass
class Position:
    value: float = 0.0
    lots: list[Lot] = field(default_factory=list)
    # The last bar the position was valued at: also what a forced sale costs.
    last: Bar | None = None
    # The last day of the price series held: after it no return is known.
    held_until: date | None = None


def _revalue(position: Position, bar: Bar | None) -> None:
    """Move a position to the day's close, where the stock traded."""
    if bar is None:
        return
    if position.last is not None:
        position.value *= bar.close / position.last.close
    position.last = bar


@dataclass
class Ledger:
    """Realized gains for the current tax year, and losses carried forward."""

    short_term: float = 0.0
    long_term: float = 0.0
    carry_short: float = 0.0
    carry_long: float = 0.0

    def tax(self, taxes: Taxes) -> float:
        st = self.short_term + self.carry_short
        lt = self.long_term + self.carry_long
        if st < 0 < lt:
            lt, st = lt + st, 0.0
        elif lt < 0 < st:
            st, lt = st + lt, 0.0
        self.carry_short, self.carry_long = min(st, 0.0), min(lt, 0.0)
        self.short_term = self.long_term = 0.0
        return (
            max(st, 0.0) * taxes.short_term_rate + max(lt, 0.0) * taxes.long_term_rate
        )


def _sell(position: Position, amount: float, day: date, ledger: Ledger) -> None:
    """Sell `amount` of a position's value, realizing gains on the oldest lots."""
    remaining = amount / position.value if position.value else 0.0
    while remaining > 1e-12 and position.lots:
        lot = position.lots[0]
        take = min(lot.fraction, remaining)
        share = take / lot.fraction
        proceeds = take * position.value
        basis = lot.basis * share
        gain = proceeds - basis
        if (day - lot.opened).days > 365:
            ledger.long_term += gain
        else:
            ledger.short_term += gain
        lot.basis -= basis
        lot.fraction -= take
        remaining -= take
        if lot.fraction <= 1e-12:
            position.lots.pop(0)
    position.value -= amount
    total = sum(lot.fraction for lot in position.lots)
    for lot in position.lots:
        lot.fraction = lot.fraction / total if total else 0.0


def _buy(position: Position, amount: float, day: date) -> None:
    new_value = position.value + amount
    for lot in position.lots:
        lot.fraction *= position.value / new_value
    position.lots.append(Lot(opened=day, fraction=amount / new_value, basis=amount))
    position.value = new_value


@dataclass
class Series:
    days: list[date]
    returns: list[float]
    costs: float = 0.0
    taxes: float = 0.0
    turnover: float = 0.0
    notes: list[str] = field(default_factory=list)
    # Of an account that may be short (short_book.py).
    borrow_paid: float = 0.0
    forced_covers: int = 0
    stopped_while_short: int = 0
    ended_on: date | None = None
    gross: list[float] = field(default_factory=list)
    net: list[float] = field(default_factory=list)

    def add(self, part: "Series") -> None:
        """Put a later window's days after this one's. An account that has ended
        makes nothing more."""
        ended = self.ended_on is not None
        self.days += part.days
        self.returns += [0.0] * len(part.days) if ended else part.returns
        if ended:
            self.gross += [0.0] * len(part.days)
            self.net += [0.0] * len(part.days)
            return
        self.gross += part.gross
        self.net += part.net
        self.borrow_paid += part.borrow_paid
        self.forced_covers += part.forced_covers
        self.stopped_while_short += part.stopped_while_short
        self.ended_on = part.ended_on
        self.costs += part.costs
        self.taxes += part.taxes
        self.turnover += part.turnover
        self.notes += part.notes


Targets = Callable[[date], dict[str, float]]


def half_spread(bar: Bar, level: Level) -> float | None:
    """The assumed half-spread in basis points, or None when it is not known."""
    return trading_costs().half_spread(bar.dollar_volume, bar.raw_close, level)


def tradable(bar: Bar | None) -> bool:
    """Whether the stock traded that day and what it costs to trade is known."""
    return bar is not None and half_spread(bar, "high") is not None


def rebalance_days(calendar: list[date], every: Rebalance, start: int = 0) -> set[date]:
    """The decision days. `every` N trading days counts from the `start`-th one."""
    if isinstance(every, int):
        return set(calendar[start::every])
    if every == "daily":
        return set(calendar)
    key = (
        (lambda d: d.isocalendar()[:2])
        if every == "weekly"
        else (lambda d: (d.year, d.month))
    )
    last: dict[Any, date] = {}
    for day in calendar:
        last[key(day)] = day
    return set(last.values())


def simulate(
    bars: Bars,
    calendar: list[date],
    decide: Targets,
    decision_days: set[date],
    costs: Costs,
    taxes: Taxes,
    level: Level,
) -> Series:
    """Daily returns of following `decide` over `calendar`, net of taxes and of the
    costs assumed at `level`."""
    positions: dict[str, Position] = {}
    cash, equity = 1.0, 1.0
    ledger = Ledger()
    pending: dict[str, float] | None = None
    series = Series(days=[], returns=[])

    def trade(symbol: str, delta: float, day: date) -> None:
        nonlocal cash
        position = positions.setdefault(symbol, Position())
        # A purchase is priced on its own bar; a sale on the last one valued.
        bar = bars.on(symbol, day) if delta > 0 else position.last
        spread = half_spread(bar, level) if bar else None
        if spread is None:
            raise ValueError(f"No dollar volume for {symbol} on {day}: no known cost")
        rate = (spread + costs.slippage_bps) / 10_000
        if delta > 0:
            delta /= 1 + rate  # the notional and its cost together fit the cash
        cost = abs(delta) * rate
        if delta > 0:
            position.last = bar
            _buy(position, delta, day)
            position.held_until = bars.series_end(symbol, day)
        else:
            _sell(position, -delta, day, ledger)
        cash -= delta + cost
        series.costs += cost
        series.turnover += abs(delta)

    for index, day in enumerate(calendar):
        for symbol, position in list(positions.items()):
            last = position.held_until
            if position.value and (last is None or last < day):
                series.notes.append(
                    f"{symbol} has no known return after {last}; sold at its last close"
                )
                trade(symbol, -position.value, day)
            _revalue(position, bars.on(symbol, day))
        if pending is not None:
            current = cash + sum(p.value for p in positions.values())
            deltas = {
                symbol: pending.get(symbol, 0.0) * current
                - positions.get(symbol, Position()).value
                for symbol in sorted(set(pending) | set(positions))
                # No bar today, or a cost nobody knows: no fill.
                if tradable(bars.on(symbol, day))
            }
            # Sells first, so buys spend cash that exists.
            for symbol, delta in sorted(deltas.items(), key=lambda item: item[1]):
                if abs(delta) > 1e-9:
                    trade(symbol, delta, day)
            pending = None
        final = index == len(calendar) - 1
        if final:
            for symbol, position in list(positions.items()):
                if position.value:
                    trade(symbol, -position.value, day)
        if final or calendar[index + 1].year != day.year:
            owed = ledger.tax(taxes)
            cash -= owed
            series.taxes += owed
        now = cash + sum(p.value for p in positions.values())
        series.days.append(day)
        series.returns.append(now / equity - 1 if index else now - 1)
        equity = now
        if day in decision_days and not final:
            pending = decide(day)
    return series


def signal_targets(
    bars: Bars,
    universe: frozenset[str],
    signal: Signal,
    context: FeatureContext,
    known_cost_only: bool = False,
) -> Targets:
    """The strategy's picks on a day, at equal weight.

    `known_cost_only` leaves out a stock whose cost the table cannot give: the
    backtester could not buy it, and would hold cash in its place.
    """
    if signal.short:
        raise ValueError("These picks are long only, and the strategy sells short")
    ranked = _ranking(bars, universe, signal, context, known_cost_only)

    def decide(day: date) -> dict[str, float]:
        chosen = _end(ranked(day), signal.select, signal.count)
        return {symbol: 1 / len(chosen) for symbol in chosen}

    return decide


def _end(ranked: list[str], select: str, count: int) -> list[str]:
    """The first names from one end of a ranking, highest value first."""
    return ranked[:count] if select == "top" else ranked[::-1][:count]


def signed_targets(
    bars: Bars, universe: frozenset[str], signal: Signal, context: FeatureContext
) -> Targets:
    """Each pick's share of the account, negative for a stock sold short. A stock
    is in one leg only: the long one takes it first."""
    ranked = _ranking(bars, universe, signal, context, known_cost_only=True)

    def decide(day: date) -> dict[str, float]:
        names = ranked(day)
        targets: dict[str, float] = {}
        legs = [(signal.select, signal.count, signal.long_share)]
        legs += [(leg.select, leg.count, -leg.share) for leg in signal.short]
        for select, count, share in legs:
            free = [symbol for symbol in names if symbol not in targets]
            chosen = _end(free, select, count) if share else []
            targets |= {symbol: share / len(chosen) for symbol in chosen}
        return targets

    return decide


def _rankable(bar: Bar | None, dollars: float, known_cost_only: bool) -> bool:
    if bar is None or (known_cost_only and not tradable(bar)):
        return False
    return (bar.dollar_volume or 0.0) >= dollars


def _ranking(
    bars: Bars,
    universe: frozenset[str],
    signal: Signal,
    context: FeatureContext,
    known_cost_only: bool,
) -> Callable[[date], list[str]]:
    """The names with a value on a day, from the highest to the lowest."""
    feature = FEATURES[signal.feature](context, signal.params)
    dollars = signal.min_dollar_volume or 0.0
    least = -math.inf if signal.min_value is None else signal.min_value

    def ranked(day: date) -> list[str]:
        scored = []
        for symbol in sorted(universe):
            if not _rankable(bars.on(symbol, day), dollars, known_cost_only):
                continue
            value = feature(symbol, day)
            if value is not None and value >= least:
                scored.append((value, symbol))
        scored.sort(reverse=True)
        return [symbol for _, symbol in scored]

    return ranked


LOOKAHEAD_SAMPLES = 20


def check_feature_lookahead(
    feature: str,
    params: dict[str, Any],
    context: FeatureContext,
    days: list[date],
    members: Callable[[date], Iterable[str]],
    refuser: str = "backtest",
) -> None:
    """Refuse a feature whose value on a day changes when later bars are removed.

    After freqtrade's lookahead analysis: recompute the feature on evenly
    spaced decision days with every later bar cut off, and compare with the
    full-history value. Any difference means the feature read the future.
    `members` names the symbols to compare on a day.
    """
    if not days:
        return
    step = max(1, len(days) // LOOKAHEAD_SAMPLES)
    full = FEATURES[feature](context, params)
    for day in days[::step][:LOOKAHEAD_SAMPLES]:
        cut = context.model_copy(update={"bars": context.bars.until(day)})
        truncated = FEATURES[feature](cut, params)
        for symbol in sorted(members(day)):
            if full(symbol, day) != truncated(symbol, day):
                raise ValueError(
                    f"Feature {feature} reads data after {day} for {symbol}: "
                    f"look-ahead bias, so the {refuser} refuses"
                )


def check_lookahead(
    bars: Bars,
    universe: frozenset[str],
    signal: Signal,
    context: FeatureContext,
    days: list[date],
) -> None:
    """The look-ahead check for a backtest's signal over its fixed universe."""
    check_feature_lookahead(
        signal.feature,
        signal.params,
        context.model_copy(update={"bars": bars}),
        days,
        lambda day: universe,
    )


def trading_days(bars: Bars, benchmark: str, window: Window) -> list[date]:
    days = [d for d in bars.days(benchmark) if window.start <= d <= window.end]
    if len(days) < 2:
        raise ValueError(
            f"The benchmark {benchmark} has no bars in {window.start}..{window.end}"
        )
    return days


def compound(returns: list[float]) -> float:
    growth = 1.0
    for r in returns:
        growth *= 1 + r
    return growth


def cagr(returns: list[float]) -> float:
    growth = compound(returns)
    if growth <= 0:
        return -1.0
    return growth ** (TRADING_DAYS / len(returns)) - 1


def sharpe(returns: list[float]) -> float:
    """Annualized, against a zero rate."""
    if len(returns) < 2:
        return 0.0
    spread = statistics.stdev(returns)
    return (
        statistics.fmean(returns) / spread * math.sqrt(TRADING_DAYS) if spread else 0.0
    )


def max_drawdown(returns: list[float]) -> float:
    peak, level, worst = 1.0, 1.0, 0.0
    for r in returns:
        level *= 1 + r
        peak = max(peak, level)
        worst = min(worst, level / peak - 1)
    return worst


class Interval(Strict):
    estimate: float
    low: float
    high: float


class Scores(Strict):
    days: int
    cagr: Interval
    sharpe: Interval
    max_drawdown: Interval
    benchmark_cagr: Interval
    excess_cagr: Interval
    deflated_sharpe: float
    trials: int
    costs: float
    taxes: float
    turnover: float
    beats_benchmark: bool


class CostedScores(Strict):
    """The same run under each assumed half-spread."""

    low: Scores
    middle: Scores
    high: Scores


class StartResult(Strict):
    """One start day of a rule traded every so many days."""

    start: int  # trading days after the window's first
    growth: float  # what 1 became
    max_drawdown: float
    forced_covers: int = 0
    ended_on: date | None = None


class Starts(Strict):
    """Every start day, none better founded than another. Results are judged on the
    middle one, so the spread is how far luck with the start day goes."""

    judged_start: int
    best: float
    middle: float
    worst: float
    results: tuple[StartResult, ...]


class FeeResult(Strict):
    """The strategy at one assumed borrow fee, on its own middle start day."""

    borrow_fee_per_year: float
    judged: bool
    starts: Starts
    scores: Scores


class ShortReport(Strict):
    fee_decides: str
    by_fee: tuple[FeeResult, ...]
    # At the judged fee and start day. Exposures are shares of equity at each close.
    gross_exposure_mean: float
    gross_exposure_max: float
    net_exposure_mean: float
    borrow_paid: float
    forced_covers: int
    stopped_while_short: int
    ended_on: date | None
    limits: tuple[str, ...]


class RivalReport(Strict):
    """The strategy against another one on the same days, both at the judged costs
    and each on its own middle start day."""

    strategy: str
    strategy_sha256: str
    cagr: Interval
    excess_cagr: Interval  # this strategy's less the rival's
    beats_rival: bool
    # The bar: the interval of the excess is above zero against both.
    beats_benchmark_and_rival: bool


@dataclass
class Outcome:
    by_cost: CostedScores
    kept: Series  # the run that is judged
    starts: Starts | None
    shorts: ShortReport | None


def _percentiles(values: list[float]) -> tuple[float, float]:
    ordered = sorted(values)
    low = ordered[int(0.025 * (len(ordered) - 1))]
    high = ordered[math.ceil(0.975 * (len(ordered) - 1))]
    return low, high


def deflated_sharpe(returns: list[float], trials: int) -> float:
    """Probability the true Sharpe beats the best of `trials` unskilled tries.

    Bailey and Lopez de Prado (2014), with per-period Sharpe ratios and the
    expected maximum of `trials` draws from the estimator's null variance.
    """
    n = len(returns)
    if n < 3:
        return 0.0
    mean = statistics.fmean(returns)
    spread = statistics.pstdev(returns)
    if not spread:
        return 0.0
    sr = mean / spread
    skew = sum(((r - mean) / spread) ** 3 for r in returns) / n
    kurtosis = sum(((r - mean) / spread) ** 4 for r in returns) / n
    normal = statistics.NormalDist()
    if trials > 1:
        expected_max = (1 - EULER_GAMMA) * normal.inv_cdf(
            1 - 1 / trials
        ) + EULER_GAMMA * (normal.inv_cdf(1 - 1 / (trials * math.e)))
        threshold = math.sqrt(1 / (n - 1)) * expected_max
    else:
        threshold = 0.0
    variance = 1 - skew * sr + (kurtosis - 1) / 4 * sr**2
    if variance <= 0:
        return 0.0
    return normal.cdf((sr - threshold) * math.sqrt(n - 1) / math.sqrt(variance))


def resample(rng: random.Random, n: int) -> list[int]:
    """The days of one circular block-bootstrap draw of `n` days."""
    block = min(BLOCK_DAYS, n)
    index: list[int] = []
    while len(index) < n:
        start = rng.randrange(n)
        index.extend((start + k) % n for k in range(block))
    return index[:n]


def score(strategy: Series, benchmark: Series, trials: int, seed: int = 0) -> Scores:
    """Point estimates with paired circular block-bootstrap 95% intervals."""
    if strategy.days != benchmark.days:
        raise ValueError("Strategy and benchmark must cover the same days")
    s, b = strategy.returns, benchmark.returns
    n = len(s)
    rng = random.Random(seed)
    samples: dict[str, list[float]] = {
        k: [] for k in ("cagr", "sharpe", "dd", "bench", "excess")
    }
    for _ in range(RESAMPLES):
        index = resample(rng, n)
        rs, rb = [s[i] for i in index], [b[i] for i in index]
        samples["cagr"].append(cagr(rs))
        samples["sharpe"].append(sharpe(rs))
        samples["dd"].append(max_drawdown(rs))
        samples["bench"].append(cagr(rb))
        samples["excess"].append(cagr(rs) - cagr(rb))

    def interval(estimate: float, key: str) -> Interval:
        low, high = _percentiles(samples[key])
        return Interval(estimate=estimate, low=low, high=high)

    excess = interval(cagr(s) - cagr(b), "excess")
    return Scores(
        days=n,
        cagr=interval(cagr(s), "cagr"),
        sharpe=interval(sharpe(s), "sharpe"),
        max_drawdown=interval(max_drawdown(s), "dd"),
        benchmark_cagr=interval(cagr(b), "bench"),
        excess_cagr=excess,
        deflated_sharpe=deflated_sharpe(s, trials),
        trials=trials,
        costs=strategy.costs,
        taxes=strategy.taxes,
        turnover=strategy.turnover,
        beats_benchmark=excess.low > 0,
    )


class VariantResult(Strict):
    signal: Signal
    scores: Scores
    by_cost: CostedScores
    starts: Starts | None = None
    shorts: ShortReport | None = None


class Fold(Strict):
    year: int
    signal: Signal


class BacktestReport(Strict):
    strategy: str
    strategy_sha256: str
    window: Literal["train", "validation", "sealed"]
    start: date
    end: date
    benchmark: str
    # Named on a sealed score, whose data it spends with start and end. A sealed
    # score recorded before this field was added reads as None.
    universe: list[str] | None = None
    variants: list[VariantResult] = []
    folds: list[Fold] = []
    # Judged under `judged_under`; by_cost gives all three. A sealed score recorded
    # before the cost table reads as None in both.
    scores: Scores
    judged_under: Level | None = None
    by_cost: CostedScores | None = None
    # Every start day, for a rule traded every so many days.
    starts: Starts | None = None
    # Set for a strategy with short legs.
    shorts: ShortReport | None = None
    # Set when it was run against another strategy.
    rival: RivalReport | None = None
    notes: list[str]
    method: str
    # Set on an answer, never in what is recorded: a proposal cites it.
    result_id: str | None = None


class Trial(Strict):
    """One recorded variant and the dates it was run on, never its result."""

    strategy: str
    strategy_sha256: str
    signal: Signal
    start: date
    end: date

    def key(self) -> str:
        """The same strategy file and variant is one trial, whatever its dates."""
        return hashlib.sha256(
            (self.strategy_sha256 + self.signal.model_dump_json()).encode()
        ).hexdigest()


class Backtester:
    """Runs one strategy's windows, counting trials and guarding the sealed one."""

    def __init__(
        self,
        lake: Path,
        strategy: StrategyFile,
        strategy_sha256: str,
        bars: Bars,
        rival: "Backtester | None" = None,
    ) -> None:
        self.strategy = strategy
        self.research = strategy.research
        self.rival = rival
        if rival is not None and len(rival.research.variants()) > 1:
            raise ValueError(
                f"{rival.strategy.id} has a grid. A strategy is compared with one "
                "fixed rule, never with the best of several picked on the same days"
            )
        self.lake = lake
        self.sha = strategy_sha256
        self.bars = bars
        self.context = FeatureContext(bars=bars, lake=lake)
        self.eval = lake / "eval"
        # Runs whose feature passed the look-ahead check: it holds at every cost.
        self._checked: set[tuple[str, Window, int]] = set()

    @property
    def _starts(self) -> range:
        every = self.research.rebalance
        return range(every if isinstance(every, int) else 1)

    def _run(
        self,
        signal: Signal,
        window: Window,
        level: Level | None = None,
        fee: float | None = None,
        start: int = 0,
    ) -> Series:
        """One variant over a window, at the costs results are judged by unless
        others are given."""
        calendar = trading_days(self.bars, self.research.benchmark, window)
        decisions = rebalance_days(calendar, self.research.rebalance, start)
        if not isinstance(self.research.rebalance, int):
            decisions |= {calendar[0]}
        checked = (signal.model_dump_json(), window, start)
        if checked not in self._checked:
            days = sorted(decisions)
            universe = self.strategy.universe
            check_lookahead(self.bars, universe, signal, self.context, days)
            self._checked.add(checked)
        level = level or trading_costs().judge_under
        costs, taxes = self.research.costs, self.research.taxes
        universe = self.strategy.universe
        if signal.short:
            from quantflux_research.short_book import simulate_book

            rules = shorting()
            fee = rules.judge_fee if fee is None else fee
            decide = signed_targets(self.bars, universe, signal, self.context)
            return simulate_book(
                self.bars, calendar, decide, decisions, costs, taxes, level, fee, rules
            )
        decide = signal_targets(
            self.bars, universe, signal, self.context, known_cost_only=True
        )
        return simulate(self.bars, calendar, decide, decisions, costs, taxes, level)

    def _best(self, signals: list[Signal], history: Window) -> Signal:
        """The variant with the best Sharpe ratio on a history, each on its own
        middle start day."""

        def judged(signal: Signal) -> float:
            runs = [self._run(signal, history, start=s) for s in self._starts]
            return sharpe(runs[_middle(runs)].returns)

        return max(signals, key=judged)

    def _benchmark(self, window: Window, level: Level) -> Series:
        calendar = trading_days(self.bars, self.research.benchmark, window)
        first = calendar[0]

        def hold(day: date) -> dict[str, float]:
            return {self.research.benchmark: 1.0}

        if not tradable(self.bars.on(self.research.benchmark, calendar[1])):
            raise ValueError(
                f"The benchmark {self.research.benchmark} has no trailing dollar "
                f"volume on {calendar[1]}, so its cost is not known: start the "
                "window later"
            )
        # Bought at the first close, as a strategy deciding the day before would.
        return simulate(
            self.bars,
            calendar,
            hold,
            {first},
            self.research.costs,
            self.research.taxes,
            level,
        )

    def _joined(
        self,
        runs: list[tuple[Signal, Window]],
        level: Level,
        fee: float | None,
        start: int,
    ) -> Series:
        joined = Series([], [])
        for signal, window in runs:
            joined.add(self._run(signal, window, level, fee, start))
        return joined

    def _score(
        self, runs: list[tuple[Signal, Window]], trials: int, notes: list[str]
    ) -> Outcome:
        """Score one or more windows, end to end: every start day at the judged
        costs, the middle one under each spread, and each borrow fee."""
        judge = trading_costs().judge_under
        by_start = [self._joined(runs, judge, None, s) for s in self._starts]
        middle = _middle(by_start)
        notes += by_start[middle].notes
        scored, benchmarks = {}, {}
        for level in LEVELS:
            bench = benchmarks[level] = Series([], [])
            for _, window in runs:
                bench.add(self._benchmark(window, level))
            judged = level == judge
            ours = (
                by_start[middle] if judged else self._joined(runs, level, None, middle)
            )
            scored[level] = score(ours, bench, trials)
        shorts = None
        if any(signal.short for signal, _ in runs):
            shorts = self._shorts(runs, by_start, benchmarks[judge], trials)
        starts = _starts(by_start) if len(by_start) > 1 else None
        return Outcome(CostedScores(**scored), by_start[middle], starts, shorts)

    def _against(
        self, found: Outcome, windows: list[Window], trials: int
    ) -> RivalReport | None:
        """The judged run against the rival's own on the same days. It is a look at
        the rival on those days, so it is one of its trials and never sealed data."""
        rival = self.rival
        if rival is None:
            return None
        whole = Window(start=windows[0].start, end=windows[-1].end)
        rival._guard(whole)
        (signal,) = rival.research.variants()
        rival._record_trials([signal], whole)
        judge = trading_costs().judge_under
        runs = [(signal, window) for window in windows]
        series = [rival._joined(runs, judge, None, s) for s in rival._starts]
        against = score(found.kept, series[_middle(series)], trials)
        beats = against.beats_benchmark
        return RivalReport(
            strategy=rival.strategy.id,
            strategy_sha256=rival.sha,
            cagr=against.benchmark_cagr,
            excess_cagr=against.excess_cagr,
            beats_rival=beats,
            beats_benchmark_and_rival=beats and _judged(found.by_cost).beats_benchmark,
        )

    def _shorts(
        self,
        runs: list[tuple[Signal, Window]],
        judged: list[Series],
        benchmark: Series,
        trials: int,
    ) -> ShortReport:
        """The same strategy at every declared borrow fee."""
        rules, level = shorting(), trading_costs().judge_under
        results = []
        for fee in rules.borrow_fees:
            at_fee = fee == rules.judge_fee
            series = (
                judged
                if at_fee
                else [self._joined(runs, level, fee, s) for s in self._starts]
            )
            results.append(
                FeeResult(
                    borrow_fee_per_year=fee,
                    judged=at_fee,
                    starts=_starts(series),
                    scores=score(series[_middle(series)], benchmark, trials),
                )
            )
        kept = judged[_middle(judged)]
        grown = ", ".join(
            f"{r.starts.middle:.2f} at {r.borrow_fee_per_year:.0%}" for r in results
        )
        return ShortReport(
            fee_decides=(
                "THE BORROW FEE DECIDES THIS RESULT AND NOBODY HERE KNOWS IT. 1 "
                f"becomes {grown} a year, on the middle start day. It is judged under "
                f"{rules.judge_fee:.0%}, because no record shows which stocks were "
                "easy to borrow on those days, or could be borrowed at all."
            ),
            by_fee=tuple(results),
            gross_exposure_mean=statistics.fmean(kept.gross),
            gross_exposure_max=max(kept.gross),
            net_exposure_mean=statistics.fmean(kept.net),
            borrow_paid=kept.borrow_paid,
            forced_covers=kept.forced_covers,
            stopped_while_short=kept.stopped_while_short,
            ended_on=kept.ended_on,
            limits=rules.limits,
        )

    def _record_trials(
        self, signals: list[Signal], window: Window
    ) -> tuple[int, list[str]]:
        """Record this run's trials append-only, then count all that bear on it.

        A run reads from the train start, where its variant is chosen, to the
        end of the window it scores.
        """
        span = Window(start=self.research.split.train.start, end=window.end)
        for signal in signals:
            trial = Trial(
                strategy=self.strategy.id,
                strategy_sha256=self.sha,
                signal=signal,
                start=span.start,
                end=span.end,
            )
            body = trial.model_dump_json().encode()
            name = f"{hashlib.sha256(body).hexdigest()}.json"
            publish(self.eval / "trials" / self.strategy.id / name, body)
        return self._count_trials(span)

    def _count_trials(self, span: Window) -> tuple[int, list[str]]:
        """This strategy's trials, and any other strategy's on overlapping dates.

        By dates, as `evaluate.record_tests` counts looks: a new name does not
        make the data new. An older layout kept only a file named by the
        trial's key, so its dates are unknown; those trials count for every
        window, and the returned notes say how many.
        """
        dated: set[str] = set()
        undated: set[str] = set()
        for path in (self.eval / "trials").glob("*/*"):
            if path.suffix != ".json":
                undated.add(path.name)
                continue
            trial = Trial.model_validate_json(path.read_bytes())
            own = trial.strategy == self.strategy.id
            if own or span.overlaps(trial.start, trial.end):
                dated.add(trial.key())
        undated -= dated
        notes = []
        if undated:
            notes.append(
                f"Trials counted whatever dates they ran on: {len(undated)}, because "
                "an older layout recorded them without dates"
            )
        outside = counted(self.lake, span.start, span.end)
        if outside:
            notes.append(
                f"{outside} of the trials counted were run outside these tools on "
                "overlapping dates (quantflux-looks)"
            )
        here = len(dated | undated) + self.research.trials_before
        return here + outside, notes

    def _refuse_spent(self, window: Window) -> None:
        """Refuse a sealed window any strategy has scored on a shared symbol.

        A record that names no universe is taken to cover every symbol.
        """
        features = {signal.feature for signal in self.research.variants()}
        for batch in overlapping(self.lake, window.start, window.end):
            if features & set(batch.features):
                raise ValueError(
                    f"This sealed data was already read for {sorted(features)} from "
                    f"{batch.start} to {batch.end}, outside these tools: "
                    f"{batch.description}. Wait for data after {batch.end}"
                )
        records = sorted((self.eval / "sealed" / "scores").glob("*.json"))
        scored = [BacktestReport.model_validate_json(p.read_bytes()) for p in records]
        spent = [
            s
            for s in scored
            if window.overlaps(s.start, s.end)
            and (s.universe is None or self.strategy.universe & set(s.universe))
        ]
        if not spent:
            return
        unnamed = ", whose older record names no universe, so it covers every symbol"
        names = "; ".join(
            f"{s.strategy} ({s.start}..{s.end}){unnamed if s.universe is None else ''}"
            for s in spent
        )
        raise ValueError(
            f"This sealed data was already scored, by {names}. A new name does not "
            f"unseal it: wait for data after {max(s.end for s in spent)}, or freeze a "
            "strategy whose sealed window does not overlap"
        )

    def _guard(self, window: Window) -> None:
        if window.end >= self.research.split.sealed.start:
            raise ValueError("This window reaches into the sealed period")

    def history(self, end: date) -> Window:
        """The history a variant is chosen on before a window scored after `end`.

        It runs from the train start to `end`, less the split's embargo: that
        many of the benchmark's trading days are dropped from its end (after
        skfolio's WalkForward purged_size and Lopez de Prado), so returns
        still correlated with the scored window do not pick the variant.
        """
        embargo = self.research.split.embargo_days
        if embargo:
            days = [d for d in self.bars.days(self.research.benchmark) if d <= end]
            if len(days) <= embargo:
                raise ValueError(
                    f"The {embargo}-day embargo leaves no history before {end}"
                )
            end = days[-1 - embargo]
        return Window(start=self.research.split.train.start, end=end)

    def chosen(self) -> Signal:
        """The variant this strategy goes to market with: the one its sealed score
        used, or before that the one best on everything ahead of the sealed window."""
        path = self.eval / "sealed" / "scores" / f"{self.strategy.id}.json"
        if path.exists():
            scored = BacktestReport.model_validate_json(path.read_bytes())
            if scored.strategy_sha256 == self.sha:
                return scored.folds[0].signal
        history = self.history(self.research.split.validation.end)
        return self._best(self.research.variants(), history)

    def forward(self, calendar: list[date]) -> tuple[Signal, Targets, set[date]]:
        """The chosen variant, its picks and its decision days, on days after its own
        windows. The run is counted as a trial."""
        if calendar[0] <= self.research.split.sealed.end:
            raise ValueError(
                f"The strategy's own windows run to {self.research.split.sealed.end}. "
                "Days it was chosen or is still to be tested on cannot judge it"
            )
        signal = self.chosen()
        if signal.short:
            raise ValueError("A paper account's shorts cannot be compared yet")
        self._record_trials([signal], Window(start=calendar[0], end=calendar[-1]))
        universe = self.strategy.universe
        decisions = rebalance_days(calendar, self.research.rebalance) | {calendar[0]}
        check_lookahead(self.bars, universe, signal, self.context, sorted(decisions))
        targets = signal_targets(self.bars, universe, signal, self.context)
        return signal, targets, decisions

    def train(self) -> BacktestReport:
        window = self.research.split.train
        self._guard(window)
        signals = self.research.variants()
        trials, notes = self._record_trials(signals, window)
        results, outcomes = [], []
        for signal in signals:
            found = self._score([(signal, window)], trials, notes)
            outcomes.append(found)
            results.append(
                VariantResult(
                    signal=signal,
                    scores=_judged(found.by_cost),
                    by_cost=found.by_cost,
                    starts=found.starts,
                    shorts=found.shorts,
                )
            )
        best = max(range(len(results)), key=lambda i: results[i].scores.sharpe.estimate)
        return self._report(
            "train",
            window,
            outcomes[best],
            notes,
            variants=results,
            rival=self._against(outcomes[best], [window], trials),
        )

    def validation(self) -> BacktestReport:
        """Walk-forward by year: each year runs the variant best before it."""
        window = self.research.split.validation
        self._guard(window)
        signals = self.research.variants()
        trials, notes = self._record_trials(signals, window)
        folds: list[Fold] = []
        runs: list[tuple[Signal, Window]] = []
        for year in range(window.start.year, window.end.year + 1):
            fold = Window(
                start=max(window.start, date(year, 1, 1)),
                end=min(window.end, date(year, 12, 31)),
            )
            # Everything from the train start up to the day before the fold,
            # which may lie in the fold's own year.
            history = self.history(fold.start - timedelta(days=1))
            chosen = self._best(signals, history)
            folds.append(Fold(year=year, signal=chosen))
            runs.append((chosen, fold))
        found = self._score(runs, trials, notes)
        rival = self._against(found, [fold for _, fold in runs], trials)
        return self._report(
            "validation", window, found, notes, folds=folds, rival=rival
        )

    def sealed(self) -> BacktestReport:
        """Score unspent sealed data once, with the variant best before it."""
        sums = self.eval / "sealed" / "SHA256SUMS"
        frozen = sums.exists() and any(
            line.split()[:2] == [self.sha, f"{self.strategy.id}.yaml"]
            for line in sums.read_text().splitlines()
        )
        if not frozen:
            raise ValueError(
                "The strategy is not frozen: run `quantflux-backtest freeze` first"
            )
        scored = self.eval / "sealed" / "scores" / f"{self.strategy.id}.json"
        if scored.exists():
            raise ValueError(
                "The sealed test was already scored; a failed strategy is retired"
            )
        window = self.research.split.sealed
        self._refuse_spent(window)
        signals = self.research.variants()
        trials, notes = self._record_trials(signals, window)
        history = self.history(self.research.split.validation.end)
        chosen = self._best(signals, history)
        report = self._report(
            "sealed",
            window,
            self._score([(chosen, window)], trials, notes),
            notes,
            universe=sorted(self.strategy.universe),
            folds=[Fold(year=window.start.year, signal=chosen)],
        )
        publish(scored, report.model_dump_json(indent=2).encode())
        return report

    def _start_line(self) -> str:
        days = len(self._starts)
        if days == 1:
            return ""
        return (
            f" The rule trades every {days} trading days, so it has {days} start days: "
            "starts gives them all, and scores are the middle one's."
        )

    def _report(
        self,
        name: Literal["train", "validation", "sealed"],
        window: Window,
        outcome: Outcome,
        notes: list[str],
        **extra: Any,
    ) -> BacktestReport:
        costs = self.research.costs
        scores = _judged(outcome.by_cost)
        table = trading_costs()
        if costs.default_half_spread_bps is not None:
            notes = [
                *notes,
                "default_half_spread_bps in the strategy file is not used: the "
                "half-spread is the declared table's",
            ]
        embargo = self.research.split.embargo_days
        embargo_line = (
            f" Embargo: the history each walk-forward or sealed variant is chosen "
            f"on ends {embargo} trading days before the window it is scored on."
            if embargo
            else ""
        )
        return BacktestReport(
            strategy=self.strategy.id,
            strategy_sha256=self.sha,
            window=name,
            start=window.start,
            end=window.end,
            benchmark=self.research.benchmark,
            scores=scores,
            judged_under=table.judge_under,
            by_cost=outcome.by_cost,
            starts=outcome.starts,
            shorts=outcome.shorts,
            notes=sorted(set(notes)),
            method=(
                f"Decide at each {self.research.rebalance} close from point-in-time "
                f"features; fill at the next close paying a half-spread plus "
                f"{costs.slippage_bps:g} bps per side; tax realized gains yearly by "
                "holding period and liquidate at the end of each window (each "
                "walk-forward year is its own window). Benchmark: buy and hold "
                f"{self.research.benchmark} on the same terms. Intervals: paired "
                f"circular block bootstrap, {BLOCK_DAYS}-day blocks, "
                f"{RESAMPLES} draws. "
                f"Sharpe deflated for {scores.trials} trials, any strategy's on "
                "overlapping dates included. Zero risk-free rate."
                f"{embargo_line} The half-spread is an ASSUMPTION by dollar volume, "
                f"not a measurement ({table.source.url}, 2013 data). These scores are "
                f"judged under its {table.judge_under} level; by_cost has all three. A "
                "stock with no trailing dollar volume is never bought."
                f"{self._start_line()}{_short_line(outcome.shorts)}"
            ),
            **extra,
        )


def _growth(series: Series) -> float:
    return compound(series.returns)


def _middle(runs: list[Series]) -> int:
    """The start day with the middle growth, the lower of two."""
    order = sorted(range(len(runs)), key=lambda i: _growth(runs[i]))
    return order[(len(order) - 1) // 2]


def _starts(runs: list[Series]) -> Starts:
    growths = [_growth(run) for run in runs]
    middle = _middle(runs)
    return Starts(
        judged_start=middle,
        best=max(growths),
        middle=growths[middle],
        worst=min(growths),
        results=tuple(
            StartResult(
                start=start,
                growth=growths[start],
                max_drawdown=max_drawdown(run.returns),
                forced_covers=run.forced_covers,
                ended_on=run.ended_on,
            )
            for start, run in enumerate(runs)
        ),
    )


def _short_line(shorts: ShortReport | None) -> str:
    if shorts is None:
        return ""
    return (
        " Shorts: a dividend that goes ex is owed, a borrow fee is charged for every "
        "calendar day, margin is checked with every short at the day's high and every "
        "long at its low, and an account under it buys all its shorts back at those "
        f"highs (rules: {shorting().source.url}). A stock that stops trading while "
        "short is closed at the higher of its last close and its sale price. "
        f"{shorts.fee_decides}"
    )


def _judged(by_cost: CostedScores) -> Scores:
    return getattr(by_cost, trading_costs().judge_under)


def freeze(lake: Path, strategy_id: str, strategy_sha256: str) -> None:
    """Append the strategy file's hash to eval/sealed/SHA256SUMS."""
    sums = lake / "eval" / "sealed" / "SHA256SUMS"
    sums.parent.mkdir(parents=True, exist_ok=True)
    line = f"{strategy_sha256}  {strategy_id}.yaml"
    if sums.exists() and line in sums.read_text().splitlines():
        return
    with sums.open("a") as handle:
        handle.write(line + "\n")


def load_bars(lake: Path, symbols: set[str]) -> Bars:
    """Daily bars from marts.fct_daily_bars, once a bar source is built.

    That mart's contract must give symbol, day, an adjusted close, the traded close
    and the trailing dollar volume.
    """
    from covenant.build.run import latest_build

    found = latest_build(lake)
    if found is None:
        raise ValueError("No warehouse has been built; run quantflux-build")
    import duckdb

    with duckdb.connect(str(found[1]), read_only=True) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'marts'"
            ).fetchall()
        }
        if "fct_daily_bars" not in tables:
            raise ValueError(
                "No daily bar source is loaded yet. Backtests need a reviewed price "
                "source (spec: vendor bars) built into marts.fct_daily_bars."
            )
        rows = connection.execute(
            "SELECT symbol, day, close, raw_close, dollar_volume_63, series_start, "
            "raw_high, raw_low "
            "FROM marts.fct_daily_bars "
            "WHERE list_contains(?, symbol) ORDER BY symbol, day",
            [sorted(symbols)],
        ).fetchall()
    series: dict[str, list[Bar]] = {}
    for symbol, day, close, raw, dollars, start, high, low in rows:
        series.setdefault(symbol, []).append(
            Bar(
                day=day,
                close=float(close),
                raw_close=float(raw),
                raw_high=float(high),
                raw_low=float(low),
                dollar_volume=None if dollars is None else float(dollars),
                series=start,
            )
        )
    return Bars(series)


def load_tester(
    lake: Path, directory: Path, strategy_id: str, against: str | None = None
) -> "Backtester":
    """A registered strategy ready to run, with a rival to compare it with if named."""
    if against == strategy_id:
        raise ValueError("A strategy is not compared with itself")
    ids = [strategy_id, *([against] if against else [])]
    if not all(re.fullmatch(STRATEGY_ID, name) for name in ids):
        raise ValueError("Not a strategy id")
    loaded = [load_strategy(directory / f"{name}.yaml") for name in ids]
    symbols = {s for strategy, _ in loaded for s in strategy.universe}
    symbols |= {strategy.research.benchmark for strategy, _ in loaded}
    bars = load_bars(lake, symbols)
    rival = Backtester(lake, *loaded[1], bars) if against else None
    return Backtester(lake, *loaded[0], bars, rival)


def strategies_dir() -> Path:
    return Path(os.environ.get("QUANTFLUX_STRATEGIES", "strategies")).resolve()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("train", "validation", "sealed", "freeze"))
    parser.add_argument("strategy")
    parser.add_argument(
        "--against",
        metavar="STRATEGY",
        help="train and validation: also compare with this strategy on the same days",
    )
    args = parser.parse_args()
    try:
        lake = lake_root()
        if args.against and args.action not in ("train", "validation"):
            raise ValueError("--against goes with train and validation only")
        if args.action == "freeze":
            strategy, sha = load_strategy(strategies_dir() / f"{args.strategy}.yaml")
            freeze(lake, strategy.id, sha)
            print(f"Froze {strategy.id} at {sha}")
            return
        tester = load_tester(lake, strategies_dir(), args.strategy, args.against)
        report = getattr(tester, args.action)()
    except (OSError, ValueError) as exc:
        sys.exit(f"Backtest refused: {exc}")
    print(json.dumps(report.model_dump(mode="json"), indent=2))
