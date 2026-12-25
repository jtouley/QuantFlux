"""Judge a signal before any portfolio is built (`quantflux-evaluate`).

After alphalens: on each rebalance day, rank a universe by a point-in-time
feature and ask whether the ranking says anything about what the names did
next. Nothing is traded, so nothing here is net of costs or taxes; it is a
cheap filter that retires a weak signal before it spends backtest trials.

- Timing is the backtester's: decide at a day's close, enter at the next close,
  hold `horizon` trading days. A forward window must end inside the evaluated
  window, so no bar after the window's end is ever read.
- A name that stops trading inside its forward window is kept and priced at its
  last close, as `simulate` sells it, and counted.
- The universe is point-in-time: either a listed set of symbols, or the top N
  by trailing median dollar volume with a minimum price, recomputed on every
  rebalance day from bars available at that close. A list of today's tickers is
  survivorship-biased; the rule is not, because delisted names are in the mart.
- Per day and horizon: the Spearman rank correlation of the feature with the
  forward returns (the information coefficient), each feature quantile's mean
  forward return less that day's universe mean, and the top-minus-bottom
  spread. Between rebalances: the share of the top and bottom quantile that is
  new, and the rank correlation of the feature with its last value.
- Means carry 95% circular block-bootstrap intervals. Forward windows that
  overlap are serially correlated, so a block covers the horizon, and the error
  is widened by what blocks of that length still miss (overlap_widening) and,
  in the intervals, by what few blocks add (few_blocks_widening).
- Every distinct test (feature, params, universe, rebalance, horizon, window)
  is recorded append-only under eval/evaluations/. The verdict is Bonferroni
  adjusted for every recorded test whose window overlaps this one.
- A strategy's variants are evaluated only on windows that stop before its
  sealed period, and a feature named on its own is refused the sealed period of
  any strategy that uses it. The feature is first recomputed with later bars
  cut off, and a value that changes refuses the run.
"""

import argparse
import hashlib
import json
import math
import random
import re
import statistics
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Literal

import duckdb
import yaml
from pydantic import AwareDatetime, Field, model_validator

from quantflux_research.backtest import (
    BLOCK_DAYS,
    RESAMPLES,
    Interval,
    Rebalance,
    Research,
    Strict,
    Window,
    _percentiles,
    check_feature_lookahead,
    load_strategy,
    rebalance_days,
    strategies_dir,
)
from quantflux_research.build import latest_build
from quantflux_research.contracts import load_contracts
from quantflux_research.features import (
    FEATURES,
    Bar,
    Bars,
    FeatureContext,
    check_known,
    close_of,
)
from quantflux_research.looks import counted
from quantflux_research.query import _check_warehouse, upstream_sources
from quantflux_research.store import lake_root, publish

MART = "fct_daily_bars"
HORIZONS = (5, 21, 63)
ALPHA = 0.05
MIN_BLOCKS = 6
NAMES_PER_QUANTILE = 2
# Fewer scored days give counts only: with two names in a quantile, five days
# pool ten rows of licensed prices, the floor a contract's derivedOutput sets.
MIN_DAYS = 5

RULE = (
    "Bonferroni. p_value is two-sided for a mean IC of zero: the mean over its "
    "block-bootstrap standard error, widened by error_widening, against "
    "Student's t with one degree of freedom fewer than the whole blocks of scored "
    "days, because few blocks estimate that error poorly. p_adjusted is p_value "
    "times tests_counted (at most 1): every distinct test recorded so far, this "
    "one included, whose window overlaps this window, because the best of many "
    f"looks is biased upward. A horizon passes when p_adjusted is under {ALPHA:g}, "
    f"fails otherwise, and is insufficient_data with fewer than {MIN_BLOCKS} "
    "bootstrap blocks of scored days, where the interval cannot be trusted."
)
CAVEATS = (
    "Gross of spreads, slippage and taxes: a spread a strategy cannot trade "
    "for less than it costs is not an edge. Backtest what passes.",
    "A delisted name is priced at its last close. A bankruptcy's final loss or "
    "a buyout's final payment after that close is not in the return.",
    "With few bootstrap blocks the intervals are too narrow. Count the blocks "
    "before trusting an interval that just clears zero.",
    "Tests are counted only when run through this tool on this lake, or recorded "
    "with quantflux-looks. Any other look makes the adjusted verdict too generous.",
)


class LiquidUniverse(Strict):
    """The `top` symbols by median dollar volume (traded price x shares) over
    their last `lookback_bars` bars, among those that traded that day at
    `min_price` or more, all as known at the day's close."""

    kind: Literal["liquid"] = "liquid"
    top: int = Field(gt=0, le=5000)
    min_price: float = Field(default=5.0, ge=0)
    lookback_bars: int = Field(default=63, gt=0, le=252)


class ListedUniverse(Strict):
    """A fixed list. Chosen with hindsight it is survivorship-biased."""

    kind: Literal["listed"] = "listed"
    symbols: tuple[str, ...] = Field(min_length=2, max_length=5000)

    @model_validator(mode="after")
    def tidy(self) -> "ListedUniverse":
        if list(self.symbols) != sorted(set(self.symbols)):
            raise ValueError("List each symbol once, in order")
        if not all(re.fullmatch(r"[A-Z0-9.\-]{1,12}", s) for s in self.symbols):
            raise ValueError("Not a ticker symbol")
        return self


Universe = LiquidUniverse | ListedUniverse


class Variant(Strict):
    feature: str
    params: dict[str, Any] = {}


class Spec(Strict):
    """One evaluation: what is ranked, over which names, days and horizons."""

    variants: tuple[Variant, ...] = Field(min_length=1)
    universe: Universe = Field(discriminator="kind")
    window: Window
    rebalance: Rebalance = "weekly"
    horizons: tuple[int, ...] = HORIZONS
    quantiles: int = Field(default=5, ge=2, le=20)

    @model_validator(mode="after")
    def checked(self) -> "Spec":
        if not 0 < len(self.horizons) <= 6 or list(self.horizons) != sorted(
            set(self.horizons)
        ):
            raise ValueError("Give one to six distinct horizons in rising order")
        if not all(0 < h <= 252 for h in self.horizons):
            raise ValueError("A horizon is 1 to 252 trading days")
        for variant in self.variants:
            check_known(variant.feature)
        return self


@dataclass(frozen=True)
class DayUniverse:
    """Who was in the universe at one day's close, and who was not and why."""

    members: tuple[str, ...]
    traded: int
    short_history: int = 0
    below_min_price: int = 0
    not_trading: int = 0

    @property
    def eligible(self) -> int:
        return self.traded - self.short_history - self.below_min_price


class Provenance(Strict):
    build_id: str
    built_at: AwareDatetime
    warehouse_sha256: str
    model: str
    model_contract_version: str
    # Per catalog source: how many raw files the build pinned and the SHA-256
    # of their hashes in order. The build manifest lists each file.
    sources: dict[str, dict[str, Any]]


@dataclass(frozen=True)
class Market:
    """What an evaluation reads: nothing in it is later than the window's end."""

    calendar: list[date]
    decisions: list[date]
    universe: dict[date, DayUniverse]
    bars: Bars
    provenance: Provenance | None = None


# --- Reading the mart -------------------------------------------------------

_CALENDAR = (
    f"SELECT DISTINCT day FROM marts.{MART} "
    "WHERE available_at <= ? AND day <= ? ORDER BY day"
)

# Bars are ordered by when they became available, so a symbol's frame holds
# only rows known by the time its newest row was: a bar that arrives late sits
# after the days it could not have informed.
_LIQUID = f"""
WITH known AS (
    SELECT symbol, day, raw_close, available_at,
        median(raw_close * volume) OVER recent AS dollar_volume,
        count(*) OVER recent AS bars
    FROM marts.{MART}
    WHERE available_at <= $last_close
    WINDOW recent AS (
        PARTITION BY symbol, series_start ORDER BY available_at, day
        ROWS BETWEEN CAST($lookback AS INTEGER) - 1 PRECEDING AND CURRENT ROW
    )
), rebalance AS (
    SELECT unnest(CAST($days AS DATE[])) AS day,
        unnest(CAST($closes AS TIMESTAMPTZ[])) AS close_at
), candidates AS (
    SELECT known.*,
        bars < CAST($lookback AS INTEGER) AS short_history,
        bars >= CAST($lookback AS INTEGER) AND raw_close < CAST($min_price AS DOUBLE)
            AS below_min_price
    FROM known JOIN rebalance
        ON known.day = rebalance.day AND known.available_at <= rebalance.close_at
), ranked AS (
    SELECT *, row_number() OVER (
        PARTITION BY day, short_history OR below_min_price
        ORDER BY dollar_volume DESC, symbol
    ) AS position
    FROM candidates
)
SELECT day, count(*) AS traded,
    count(*) FILTER (WHERE short_history) AS short_history,
    count(*) FILTER (WHERE below_min_price) AS below_min_price,
    coalesce(list(symbol ORDER BY symbol) FILTER (
        WHERE NOT short_history AND NOT below_min_price
            AND position <= CAST($top AS INTEGER)
    ), []) AS members
FROM ranked GROUP BY day ORDER BY day
"""

_BARS = f"""
SELECT bars.symbol, list(bars.day ORDER BY bars.day),
    list(bars.close ORDER BY bars.day), list(bars.series_start ORDER BY bars.day)
FROM marts.{MART} AS bars
JOIN (SELECT unnest(CAST(? AS VARCHAR[])) AS symbol) AS wanted USING (symbol)
WHERE bars.available_at <= ? AND bars.day <= ?
GROUP BY bars.symbol
"""


def liquid_members(
    connection: duckdb.DuckDBPyConnection, days: list[date], rule: LiquidUniverse
) -> dict[date, DayUniverse]:
    """Each day's members under the liquidity rule, from bars known at its close."""
    if not days:
        return {}
    rows = connection.execute(
        _LIQUID,
        {
            "last_close": close_of(days[-1]),
            "lookback": rule.lookback_bars,
            "days": days,
            "closes": [close_of(day) for day in days],
            "min_price": rule.min_price,
            "top": rule.top,
        },
    ).fetchall()
    found = {
        day: DayUniverse(
            members=tuple(members),
            traded=traded,
            short_history=short,
            below_min_price=cheap,
        )
        for day, traded, short, cheap, members in rows
    }
    return {day: found.get(day, DayUniverse(members=(), traded=0)) for day in days}


def listed_members(
    bars: Bars, days: list[date], rule: ListedUniverse
) -> dict[date, DayUniverse]:
    """Each day's members of a fixed list: the listed names with a bar that day."""
    universe = {}
    for day in days:
        members = tuple(s for s in rule.symbols if bars.on(s, day) is not None)
        universe[day] = DayUniverse(
            members=members,
            traded=len(members),
            not_trading=len(rule.symbols) - len(members),
        )
    return universe


def read_bars(
    connection: duckdb.DuckDBPyConnection, symbols: set[str], end: date
) -> Bars:
    """The symbols' total-return closes up to `end`, and nothing after it."""
    rows = connection.execute(_BARS, [sorted(symbols), close_of(end), end]).fetchall()
    return Bars(
        {
            symbol: [
                Bar(day=day, close=close, series=start)
                for day, close, start in zip(days, closes, starts, strict=True)
            ]
            for symbol, days, closes, starts in rows
        }
    )


def _provenance(lake: Path) -> tuple[Provenance, Path]:
    found = latest_build(lake)
    if found is None:
        raise ValueError("No warehouse has been built; run quantflux-build")
    manifest, path = found
    _check_warehouse(manifest, path)
    sources = {}
    for source in upstream_sources(MART):
        files = manifest.inputs.get(source, [])
        digest = hashlib.sha256(
            "\n".join(sorted(f.raw_sha256 for f in files)).encode()
        ).hexdigest()
        sources[source] = {"files": len(files), "raw_sha256_of_hashes": digest}
    return (
        Provenance(
            build_id=manifest.build_id,
            built_at=manifest.built_at,
            warehouse_sha256=manifest.warehouse_sha256,
            model=MART,
            model_contract_version=load_contracts()[MART].version,
            sources=sources,
        ),
        path,
    )


def read_market(
    connection: duckdb.DuckDBPyConnection, spec: Spec, provenance: Provenance | None
) -> Market:
    """The calendar, each rebalance day's universe and its members' bars."""
    window = spec.window
    calendar = [
        row[0]
        for row in connection.execute(
            _CALENDAR, [close_of(window.end), window.end]
        ).fetchall()
    ]
    inside = [day for day in calendar if day >= window.start]
    if len(inside) < 2:
        raise ValueError(f"No trading days in {window.start}..{window.end}")
    decisions = sorted(rebalance_days(inside, spec.rebalance))
    if isinstance(spec.universe, LiquidUniverse):
        universe = liquid_members(connection, decisions, spec.universe)
        symbols = {s for day in universe.values() for s in day.members}
        bars = read_bars(connection, symbols, window.end)
    else:
        bars = read_bars(connection, set(spec.universe.symbols), window.end)
        universe = listed_members(bars, decisions, spec.universe)
    return Market(calendar, decisions, universe, bars, provenance)


def load_market(lake: Path, spec: Spec) -> Market:
    provenance, path = _provenance(lake)
    with duckdb.connect(str(path), read_only=True) as connection:
        tables = connection.execute(
            "SELECT count(*) FROM information_schema.tables "
            "WHERE table_schema = 'marts' AND table_name = ?",
            [MART],
        ).fetchone()
        if not tables or not tables[0]:
            raise ValueError(f"No daily bar source is built into marts.{MART} yet")
        return read_market(connection, spec, provenance)


# --- Cross-sections ----------------------------------------------------------


def ranks(values: list[float]) -> list[float]:
    """Ranks from 1, ties sharing the average of the ranks they span."""
    order = sorted(range(len(values)), key=values.__getitem__)
    out = [0.0] * len(values)
    start = 0
    while start < len(order):
        end = start
        while end + 1 < len(order) and values[order[end + 1]] == values[order[start]]:
            end += 1
        for position in range(start, end + 1):
            out[order[position]] = (start + end) / 2 + 1
        start = end + 1
    return out


def _correlation(x: list[float], y: list[float]) -> float | None:
    mean_x, mean_y = statistics.fmean(x), statistics.fmean(y)
    cross = sum((a - mean_x) * (b - mean_y) for a, b in zip(x, y, strict=True))
    spread = math.sqrt(
        sum((a - mean_x) ** 2 for a in x) * sum((b - mean_y) ** 2 for b in y)
    )
    return cross / spread if spread else None


def spearman(x: list[float], y: list[float]) -> float | None:
    """The rank correlation, or None when either side does not vary."""
    if len(x) < 2:
        return None
    return _correlation(ranks(x), ranks(y))


def buckets(values: list[float], quantiles: int) -> list[int]:
    """Each value's quantile, 0 the lowest: equal counts by rank, ties together."""
    n = len(values)
    return [
        min(quantiles, max(1, math.ceil(rank * quantiles / n))) - 1
        for rank in ranks(values)
    ]


@dataclass(frozen=True)
class Scored:
    """One rebalance day's universe with a feature value for each scored name."""

    day: date
    members: int
    symbols: tuple[str, ...]
    values: tuple[float, ...]
    buckets: tuple[int, ...] | None  # None: too few names, or an empty quantile


def score_day(
    feature: Any, day: date, members: tuple[str, ...], quantiles: int
) -> Scored:
    pairs = [(s, v) for s in members if (v := feature(s, day)) is not None]
    symbols = tuple(s for s, _ in pairs)
    values = tuple(float(v) for _, v in pairs)
    groups = None
    if len(values) >= NAMES_PER_QUANTILE * quantiles:
        groups = tuple(buckets(list(values), quantiles))
        if len(set(groups)) < quantiles:
            groups = None
    return Scored(day, len(members), symbols, values, groups)


@dataclass(frozen=True)
class DayStats:
    day: date
    ic: float
    excess: tuple[float, ...]  # each quantile's mean return less the universe's
    delisted: int

    @property
    def spread(self) -> float:
        return self.excess[-1] - self.excess[0]


def forward_returns(
    bars: Bars, symbols: tuple[str, ...], entry: date, exit_day: date
) -> tuple[list[float], int]:
    """Each symbol's return from its close at `entry` to its close at `exit_day`.

    A symbol with no bar on a day is priced at its last close before it, so a
    name that stopped trading keeps its last price; those are counted. So does one
    whose series ended, though its ticker came back.
    """
    returns, stopped = [], 0
    for symbol in symbols:
        last = bars.series_end(symbol, entry)
        if last is None:
            raise ValueError(f"{symbol} has no bar by {entry}")  # was scored that day
        bought = bars.asof(symbol, entry)
        sold = bars.asof(symbol, min(last, exit_day))
        assert bought is not None and sold is not None  # noqa: S101  (a series has bars)
        stopped += last < exit_day
        returns.append(sold.close / bought.close - 1)
    return returns, stopped


def day_stats(scored: Scored, returns: list[float], stopped: int) -> DayStats | None:
    """A day's IC and quantile returns, or None when a rank does not vary."""
    if scored.buckets is None:
        return None
    ic = spearman(list(scored.values), returns)
    if ic is None:
        return None
    quantiles = max(scored.buckets) + 1
    sums, counts = [0.0] * quantiles, [0] * quantiles
    for bucket, value in zip(scored.buckets, returns, strict=True):
        sums[bucket] += value
        counts[bucket] += 1
    mean = statistics.fmean(returns)
    excess = tuple(s / c - mean for s, c in zip(sums, counts, strict=True))
    return DayStats(scored.day, ic, excess, stopped)


# --- Summaries ---------------------------------------------------------------


def bootstrap_means(
    columns: list[list[float]], block: int, seed: int = 0
) -> list[list[float]]:
    """RESAMPLES circular block-bootstrap means of each column, drawn together.

    Each draw takes the same blocks from every column, so differences between
    columns keep their pairing.
    """
    n = len(columns[0])
    block = max(1, min(block, n))
    prefixes = []
    for column in columns:
        prefix = [0.0]
        for value in column + column:
            prefix.append(prefix[-1] + value)
        prefixes.append(prefix)
    lengths = [block] * (n // block) + ([n % block] if n % block else [])
    rng = random.Random(seed)
    samples: list[list[float]] = [[] for _ in columns]
    for _ in range(RESAMPLES):
        starts = [rng.randrange(n) for _ in lengths]
        for prefix, sample in zip(prefixes, samples, strict=True):
            total = sum(
                prefix[start + length] - prefix[start]
                for start, length in zip(starts, lengths, strict=True)
            )
            sample.append(total / n)
    return samples


def overlap_widening(horizon: int, gap: int, block: int, scored: int) -> float:
    """How much too small a block bootstrap's error is, for `scored` periods.

    Windows of `horizon` days starting `gap` days apart share returns, so two that
    are k periods apart correlate by 1 - k x gap / horizon. Blocks of `block`
    periods see only 1 - k / block of that. The bootstrap also measures spread
    about the sample's own mean, which hides block / scored of the variance. The
    result is exact for independent daily returns. Without it a 5% test of a
    worthless signal passed 9%. Under MIN_BLOCKS blocks, where there is no
    verdict, it is worked out as if there were that many.
    """
    shared = [1 - k * gap / horizon for k in range(1, math.ceil(horizon / gap))]
    full = 1 + 2 * sum(shared)
    seen = 1 + 2 * sum(max(0.0, 1 - k / block) * s for k, s in enumerate(shared, 1))
    hidden = full * block / max(scored, MIN_BLOCKS * block)
    return math.sqrt(full / (seen - hidden))


def few_blocks_widening(freedom: int) -> float:
    """Student's t over the normal at 97.5%, so that an interval excludes zero
    when p_value, which uses t, is under 5%."""
    low, high = 0.0, 100.0
    for _ in range(60):
        t = (low + high) / 2
        tail = incomplete_beta(freedom / 2, 0.5, freedom / (freedom + t * t))
        low, high = (t, high) if tail > ALPHA else (low, t)
    return low / statistics.NormalDist().inv_cdf(1 - ALPHA / 2)


def _widened(values: list[float], sample: list[float], by: float) -> list[float]:
    """The bootstrap means, `by` times as far from the mean they were drawn around."""
    mean = statistics.fmean(values)
    return [mean + by * (value - mean) for value in sample]


def _interval(values: list[float], sample: list[float]) -> Interval:
    low, high = _percentiles(sample)
    return Interval(estimate=statistics.fmean(values), low=low, high=high)


def _beta_fraction(a: float, b: float, x: float) -> float:
    """The continued fraction of the incomplete beta function (Lentz's method)."""
    tiny = 1e-300
    c, d = 1.0, 1 / max(abs(1 - (a + b) * x / (a + 1)), tiny)
    result = d
    for m in range(1, 300):
        for numerator in (
            m * (b - m) * x / ((a + 2 * m - 1) * (a + 2 * m)),
            -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1)),
        ):
            d = 1 / _away_from_zero(1 + numerator * d, tiny)
            c = _away_from_zero(1 + numerator / c, tiny)
            result *= d * c
        if abs(d * c - 1) < 1e-14:
            break
    return result


def _away_from_zero(value: float, tiny: float) -> float:
    return value if abs(value) > tiny else tiny


def incomplete_beta(a: float, b: float, x: float) -> float:
    """The regularized incomplete beta function I_x(a, b)."""
    if x <= 0 or x >= 1:
        return 0.0 if x <= 0 else 1.0
    front = math.exp(
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log(1 - x)
    )
    if x < (a + 1) / (a + b + 2):
        return front * _beta_fraction(a, b, x) / a
    return 1 - front * _beta_fraction(b, a, 1 - x) / b


def p_value(mean: float, sample: list[float], freedom: int) -> float:
    """Two-sided, for a true mean of zero: the mean over its bootstrap standard
    error, against Student's t with `freedom` degrees of freedom."""
    error = statistics.pstdev(sample)
    if not error:
        return 0.0 if mean else 1.0
    t = mean / error
    return incomplete_beta(freedom / 2, 0.5, freedom / (freedom + t * t))


class YearIC(Strict):
    year: int
    days: int
    mean_ic: float


class HorizonResult(Strict):
    horizon: int
    days: int
    days_window_past_end: int
    days_unscored: int
    block_periods: int
    blocks: float
    error_widening: float = 1.0
    ic: Interval | None = None
    ic_stdev: float | None = None
    ic_positive_share: float | None = None
    ic_by_year: list[YearIC] = []
    quantile_excess_return: list[Interval] = []
    spread: Interval | None = None
    priced_at_last_close: int = 0
    p_value: float | None = None
    tests_counted: int
    p_adjusted: float | None = None
    verdict: Literal["passes", "fails", "insufficient_data"]


def summarise(
    horizon: int,
    stats: list[DayStats],
    past_end: int,
    unscored: int,
    block: int,
    tests: int,
    widening: float = 1.0,
) -> HorizonResult:
    """One horizon's days into means, intervals and the adjusted verdict."""
    shell = {
        "horizon": horizon,
        "days": len(stats),
        "days_window_past_end": past_end,
        "days_unscored": unscored,
        "block_periods": block,
        "blocks": len(stats) / block,
        "error_widening": widening,
        "tests_counted": tests,
    }
    if len(stats) < MIN_DAYS:
        return HorizonResult(**shell, verdict="insufficient_data")
    ics = [s.ic for s in stats]
    spreads = [s.spread for s in stats]
    by_quantile = [[s.excess[q] for s in stats] for q in range(len(stats[0].excess))]
    columns = [ics, spreads, *by_quantile]
    samples = [
        _widened(column, sample, widening)
        for column, sample in zip(columns, bootstrap_means(columns, block), strict=True)
    ]
    freedom = max(1, len(stats) // block - 1)
    p = p_value(statistics.fmean(ics), samples[0], freedom)
    # The p-value allows for few blocks through t; the intervals do so here.
    by = few_blocks_widening(freedom)
    samples = [_widened(c, s, by) for c, s in zip(columns, samples, strict=True)]
    adjusted = min(1.0, p * tests)
    enough = len(stats) >= MIN_BLOCKS * block
    years = sorted({s.day.year for s in stats})
    return HorizonResult(
        **shell,
        ic=_interval(ics, samples[0]),
        ic_stdev=statistics.stdev(ics),
        ic_positive_share=sum(ic > 0 for ic in ics) / len(ics),
        ic_by_year=[_year(year, stats) for year in years],
        quantile_excess_return=[
            _interval(c, s) for c, s in zip(by_quantile, samples[2:], strict=True)
        ],
        spread=_interval(spreads, samples[1]),
        priced_at_last_close=sum(s.delisted for s in stats),
        p_value=p,
        p_adjusted=adjusted,
        verdict=(
            "insufficient_data"
            if not enough
            else "passes"
            if adjusted < ALPHA
            else "fails"
        ),
    )


def _year(year: int, stats: list[DayStats]) -> YearIC:
    ics = [s.ic for s in stats if s.day.year == year]
    return YearIC(year=year, days=len(ics), mean_ic=statistics.fmean(ics))


class Persistence(Strict):
    """How much the ranking changes from one rebalance to the next."""

    pairs: int
    top_turnover: Interval | None = None
    bottom_turnover: Interval | None = None
    rank_autocorrelation: Interval | None = None


def _new_share(now: Scored, before: Scored, bucket: int) -> float:
    """The share of a quantile's names that were not in it at the last rebalance."""
    assert now.buckets is not None and before.buckets is not None  # noqa: S101  (scored: it has buckets)
    current = {s for s, b in zip(now.symbols, now.buckets, strict=True) if b == bucket}
    earlier = {
        s for s, b in zip(before.symbols, before.buckets, strict=True) if b == bucket
    }
    return len(current - earlier) / len(current)


def _rank_autocorrelation(now: Scored, before: Scored) -> float | None:
    earlier = dict(zip(before.symbols, before.values, strict=True))
    both = [
        (v, earlier[s])
        for s, v in zip(now.symbols, now.values, strict=True)
        if s in earlier
    ]
    return spearman([a for a, _ in both], [b for _, b in both])


def persistence(scored: list[Scored], block: int) -> Persistence:
    """Turnover of the end quantiles and rank autocorrelation between rebalances."""
    top, bottom, auto = [], [], []
    for before, now in zip(scored, scored[1:], strict=False):
        if before.buckets is None or now.buckets is None:
            continue
        correlation = _rank_autocorrelation(now, before)
        if correlation is None:
            continue
        top.append(_new_share(now, before, max(now.buckets)))
        bottom.append(_new_share(now, before, 0))
        auto.append(correlation)
    if len(auto) < 2:
        return Persistence(pairs=len(auto))
    samples = bootstrap_means([top, bottom, auto], block)
    return Persistence(
        pairs=len(auto),
        top_turnover=_interval(top, samples[0]),
        bottom_turnover=_interval(bottom, samples[1]),
        rank_autocorrelation=_interval(auto, samples[2]),
    )


class VariantResult(Strict):
    feature: str
    params: dict[str, Any]
    names_per_day: float
    coverage: float
    without_a_value: int
    persistence: Persistence
    horizons: list[HorizonResult]


def spacing(calendar: list[date], decisions: list[date]) -> int:
    """The usual number of trading days from one rebalance day to the next."""
    index = {day: i for i, day in enumerate(calendar)}
    gaps = [index[b] - index[a] for a, b in zip(decisions, decisions[1:], strict=False)]
    return max(1, round(statistics.median(gaps))) if gaps else 1


def block_periods(horizon: int, gap: int) -> int:
    """Rebalance periods in one bootstrap block: enough to cover the forward
    window, and never less than the backtester's block of trading days."""
    return max(1, math.ceil(max(horizon, BLOCK_DAYS) / gap))


def evaluate_horizon(
    market: Market, scored: list[Scored], horizon: int, tests: int
) -> HorizonResult:
    index = {day: i for i, day in enumerate(market.calendar)}
    stats: list[DayStats] = []
    past_end = unscored = 0
    for section in scored:
        exit_index = index[section.day] + 1 + horizon
        if exit_index >= len(market.calendar):
            past_end += 1
            continue
        entry = market.calendar[index[section.day] + 1]
        returns, stopped = forward_returns(
            market.bars, section.symbols, entry, market.calendar[exit_index]
        )
        result = day_stats(section, returns, stopped)
        if result is None:
            unscored += 1
        else:
            stats.append(result)
    gap = spacing(market.calendar, market.decisions)
    block = block_periods(horizon, gap)
    widening = overlap_widening(horizon, gap, block, len(stats))
    return summarise(horizon, stats, past_end, unscored, block, tests, widening)


def evaluate_variant(
    market: Market,
    variant: Variant,
    spec: Spec,
    tests: int,
    context: FeatureContext,
) -> VariantResult:
    """One feature over the market, at every horizon."""
    feature = FEATURES[variant.feature](context, variant.params)
    scored = [
        score_day(feature, day, market.universe[day].members, spec.quantiles)
        for day in market.decisions
    ]
    members = sum(s.members for s in scored)
    names = sum(len(s.symbols) for s in scored)
    gap = spacing(market.calendar, market.decisions)
    return VariantResult(
        feature=variant.feature,
        params=variant.params,
        names_per_day=names / len(scored),
        coverage=names / members if members else 0.0,
        without_a_value=members - names,
        persistence=persistence(scored, block_periods(BLOCK_DAYS, gap)),
        horizons=[evaluate_horizon(market, scored, h, tests) for h in spec.horizons],
    )


# --- Counting looks ----------------------------------------------------------


class Look(Strict):
    """One recorded test: its identity, never its result."""

    feature: str
    params: dict[str, Any]
    universe: Universe = Field(discriminator="kind")
    rebalance: Rebalance
    horizon: int
    start: date
    end: date


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def record_tests(lake: Path, spec: Spec) -> tuple[int, int]:
    """Record this evaluation's tests, then count every look on these days.

    Returns the recorded tests whose window overlaps this one (these included, and
    those recorded with quantflux-looks), and the distinct feature and parameter
    variants run here among them.
    """
    directory = lake / "eval" / "evaluations"
    for variant in spec.variants:
        for horizon in spec.horizons:
            test = Look(
                feature=variant.feature,
                params=variant.params,
                universe=spec.universe,
                rebalance=spec.rebalance,
                horizon=horizon,
                start=spec.window.start,
                end=spec.window.end,
            )
            body = _canonical(test.model_dump(mode="json")).encode()
            name = hashlib.sha256(body).hexdigest()
            publish(directory / f"{name}.json", body)
    overlapping = [
        test
        for path in sorted(directory.glob("*.json"))
        if (test := Look.model_validate_json(path.read_bytes())).start
        <= spec.window.end
        and test.end >= spec.window.start
    ]
    variants = {(t.feature, _canonical(t.params)) for t in overlapping}
    outside = counted(lake, spec.window.start, spec.window.end)
    return len(overlapping) + outside, len(variants)


# --- The report --------------------------------------------------------------


class UniverseCounts(Strict):
    """Averages per rebalance day, and totals over the window."""

    rebalance_days: int
    traded_per_day: float
    short_history_per_day: float
    below_min_price_per_day: float
    eligible_per_day: float
    members_per_day: float
    listed_not_trading_per_day: float
    distinct_members: int
    days_without_members: int


class EvaluationReport(Strict):
    strategy: str | None = None
    strategy_sha256: str | None = None
    start: date
    end: date
    rebalance: Rebalance
    universe: Universe = Field(discriminator="kind")
    quantiles: int
    universe_counts: UniverseCounts
    variants: list[VariantResult]
    tests_counted: int
    variants_tried: int
    rule: str
    method: str
    caveats: list[str]
    provenance: Provenance | None
    result_id: str | None = None


def universe_counts(market: Market) -> UniverseCounts:
    days = [market.universe[day] for day in market.decisions]

    def mean(values: list[int]) -> float:
        return statistics.fmean(values) if values else 0.0

    return UniverseCounts(
        rebalance_days=len(days),
        traded_per_day=mean([d.traded for d in days]),
        short_history_per_day=mean([d.short_history for d in days]),
        below_min_price_per_day=mean([d.below_min_price for d in days]),
        eligible_per_day=mean([d.eligible for d in days]),
        members_per_day=mean([len(d.members) for d in days]),
        listed_not_trading_per_day=mean([d.not_trading for d in days]),
        distinct_members=len({s for d in days for s in d.members}),
        days_without_members=sum(not d.members for d in days),
    )


def _method(spec: Spec, gap: int) -> str:
    rule = spec.universe
    if isinstance(rule, LiquidUniverse):
        universe = (
            f"the top {rule.top} symbols by median traded price x volume over "
            f"their last {rule.lookback_bars} bars, among those trading that day "
            f"at {rule.min_price:g} or more, from bars available at that close"
        )
    else:
        universe = f"{len(rule.symbols)} listed symbols, those with a bar that day"
    blocks = ", ".join(f"{block_periods(h, gap)} for {h} days" for h in spec.horizons)
    return (
        f"On each {spec.rebalance} rebalance close the universe is {universe}. "
        "A name is scored when its feature has a value, and a day when it has "
        f"{NAMES_PER_QUANTILE} names per quantile and no empty quantile. Forward "
        "returns enter at the next close and hold the horizon in trading days "
        "of the total-return index; a window running past the end is not used, "
        "and a name that stops trading is priced at its last close. IC: "
        "Spearman rank correlation of feature and forward return that day. "
        f"Quantiles: {spec.quantiles} equal counts by rank, each mean return "
        "less that day's mean over scored names; spread is top less bottom. "
        "Turnover: the share of a quantile not in it at the last rebalance. "
        f"Intervals: 95% circular block bootstrap, {RESAMPLES} draws. Forward "
        "windows that overlap are serially correlated, so a block covers the "
        f"horizon and at least {BLOCK_DAYS} trading days; rebalances are {gap} "
        f"trading days apart, giving blocks in rebalance periods of {blocks}. Blocks "
        "still miss part of the error, so intervals and p-values are widened by each "
        "horizon's error_widening, and its intervals again by Student's t over the "
        "normal, to agree with the p-value."
    )


def evaluate(market: Market, spec: Spec, lake: Path) -> EvaluationReport:
    """Check every variant for look-ahead, record the tests, then score them."""
    context = FeatureContext(bars=market.bars, lake=lake)
    for variant in spec.variants:
        check_feature_lookahead(
            variant.feature,
            variant.params,
            context,
            market.decisions,
            lambda day: market.universe[day].members,
            refuser="evaluation",
        )
    tests, tried = record_tests(lake, spec)
    return EvaluationReport(
        start=spec.window.start,
        end=spec.window.end,
        rebalance=spec.rebalance,
        universe=spec.universe,
        quantiles=spec.quantiles,
        universe_counts=universe_counts(market),
        variants=[
            evaluate_variant(market, variant, spec, tests, context)
            for variant in spec.variants
        ],
        tests_counted=tests,
        variants_tried=tried,
        rule=RULE,
        method=_method(spec, spacing(market.calendar, market.decisions)),
        caveats=list(CAVEATS),
        provenance=market.provenance,
    )


# --- Requests ----------------------------------------------------------------


class Request(Strict):
    """What a caller may ask for: values only."""

    strategy_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9-]{1,63}$")
    feature: str | None = None
    params: dict[str, Any] = {}
    start: date | None = None
    end: date | None = None
    universe_top: int | None = None
    min_price: float = 5.0
    symbols: tuple[str, ...] | None = None
    rebalance: Rebalance | None = None
    horizons: tuple[int, ...] = HORIZONS
    quantiles: int = 5

    @model_validator(mode="before")
    @classmethod
    def defaults(cls, data: Any) -> Any:
        """A caller that sends null for params or horizons means the default."""
        if not isinstance(data, dict):
            return data
        return {
            key: value
            for key, value in data.items()
            if value is not None or key not in ("params", "horizons")
        }

    def universe(self, fallback: frozenset[str] | None) -> Universe:
        if self.universe_top is not None and self.symbols is not None:
            raise ValueError("Give universe_top or symbols, not both")
        if self.universe_top is not None:
            return LiquidUniverse(top=self.universe_top, min_price=self.min_price)
        symbols = self.symbols if self.symbols is not None else fallback
        if symbols is None:
            raise ValueError("Give universe_top or symbols")
        return ListedUniverse(symbols=tuple(sorted(set(symbols))))


def _distinct(variants: list[Variant]) -> tuple[Variant, ...]:
    seen: dict[str, Variant] = {}
    for variant in variants:
        seen.setdefault(_canonical(variant.model_dump()), variant)
    return tuple(seen.values())


def strategy_spec(request: Request, directory: Path) -> tuple[Spec, str, str]:
    """A strategy's variants on a window that stops before its sealed period."""
    if request.feature is not None or request.params:
        raise ValueError("A strategy names its own feature and params")
    strategy, sha = load_strategy(directory / f"{request.strategy_id}.yaml")
    research = strategy.research
    train = research.split.train
    window = Window(start=request.start or train.start, end=request.end or train.end)
    if window.end >= research.split.sealed.start:
        raise ValueError("This window reaches into the sealed period")
    spec = Spec(
        variants=_distinct(
            [Variant(feature=s.feature, params=s.params) for s in research.variants()]
        ),
        universe=request.universe(strategy.universe),
        window=window,
        rebalance=request.rebalance or research.rebalance,
        horizons=request.horizons,
        quantiles=request.quantiles,
    )
    return spec, strategy.id, sha


def plain_spec(request: Request) -> Spec:
    if request.feature is None:
        raise ValueError("Give a feature or a strategy_id")
    if request.start is None or request.end is None:
        raise ValueError("Without a strategy, give start and end")
    return Spec(
        variants=(Variant(feature=request.feature, params=request.params),),
        universe=request.universe(None),
        window=Window(start=request.start, end=request.end),
        rebalance=request.rebalance or "weekly",
        horizons=request.horizons,
        quantiles=request.quantiles,
    )


def check_sealed(spec: Spec, directory: Path) -> None:
    """Refuse a window inside the sealed period of a strategy on the same feature."""
    features = {v.feature for v in spec.variants}
    for path in sorted(directory.glob("*.yaml")):
        research = (yaml.safe_load(path.read_bytes()) or {}).get("research")
        if not research:
            continue
        plan = Research.model_validate(research)
        sealed = plan.split.sealed
        if (
            features & {v.feature for v in plan.variants()}
            and spec.window.start <= sealed.end
            and spec.window.end >= sealed.start
        ):
            raise ValueError(
                f"This window reaches into the sealed period of {path.stem}, "
                "which uses the same feature"
            )


def run(
    lake: Path, request: Request, directory: Path | None = None
) -> EvaluationReport:
    """Answer a request from the lake's latest build."""
    directory = directory or strategies_dir()
    if request.strategy_id is None:
        spec, strategy, sha = plain_spec(request), None, None
    else:
        spec, strategy, sha = strategy_spec(request, directory)
    check_sealed(spec, directory)
    report = evaluate(load_market(lake, spec), spec, lake)
    return report.model_copy(update={"strategy": strategy, "strategy_sha256": sha})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--strategy", help="a strategy id: its variants and split")
    parser.add_argument("--feature", choices=sorted(FEATURES))
    parser.add_argument("--params", default="{}", help="the feature's params, as JSON")
    parser.add_argument("--start", type=date.fromisoformat)
    parser.add_argument("--end", type=date.fromisoformat)
    parser.add_argument("--top", type=int, help="the top N by dollar volume")
    parser.add_argument("--min-price", type=float, default=5.0)
    parser.add_argument("--symbols", nargs="+", help="a fixed list instead of --top")
    parser.add_argument("--rebalance", choices=("daily", "weekly", "monthly"))
    parser.add_argument("--horizons", type=int, nargs="+", default=list(HORIZONS))
    parser.add_argument("--quantiles", type=int, default=5)
    args = parser.parse_args()
    try:
        request = Request(
            strategy_id=args.strategy,
            feature=args.feature,
            params=json.loads(args.params),
            start=args.start,
            end=args.end,
            universe_top=args.top,
            min_price=args.min_price,
            symbols=None if args.symbols is None else tuple(args.symbols),
            rebalance=args.rebalance,
            horizons=tuple(args.horizons),
            quantiles=args.quantiles,
        )
        report = run(lake_root(), request)
    except (OSError, ValueError) as exc:
        sys.exit(f"Evaluation refused: {exc}")
    print(json.dumps(report.model_dump(mode="json"), indent=2))
