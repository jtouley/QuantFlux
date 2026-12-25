"""Which strategy may be called better, which one goes, and which one earned more money.

Every strategy has an account of its own, with the same cash, and is measured on the
same sessions against two bars: an index fund and the owner's own rule. What counts is
the mean difference of the daily returns, after costs, with a block-bootstrap interval.

The rules are declared before the first trade and are the same for all:

- Nobody is judged before `FIRST_LOOK` sessions in common, and then only every
  `LOOK_EVERY`. Looking every evening finds a winner by chance soon enough.
- Better, or worse, means that the interval at a look leaves out zero.
- A strategy goes when it has lost the declared share of its cash, or when it is worse
  than the owner's rule. It then sells what it holds and buys no more, for good.
- A strategy has earned more money when it is better than both bars. Until then every
  account keeps the same.

Calibrated on the noise of 36 real strategies, 18 ranked and 18 threshold ones, over the
380 sessions to 2026-12-24, each trade paying a flat 10 basis points: 400 runs of two
years each, with every true difference taken out. How often one strategy is called
better by mistake at any look, against the index fund and against a threshold rule:

    first look    40 (one look)    63         126        252 sessions
    at 95%        14%, 9%          18%, 12%   12%, 8%    9%, 6%
    at 99%        9%, 6%           8%, 6%     5%, 4%     3%, 3%

So 126 sessions at 99% is the earliest look here that is wrong about one time in twenty.
That is for one strategy: with ten of them, expect one false "better" against one bar in
every few years. Money follows only from beating both bars.

What it can see is little. Four times in five it finds a difference to the index fund of
95% a year after 126 sessions, 67% after 252 and 47% after 504, and to a threshold rule
of 137%, 97% and 68%. After 40 sessions it takes 170% and 240%: **forty days cannot tell
two strategies apart.** A true 20% a year takes over ten years to show.
"""

import math
import random
import statistics
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal, NamedTuple

from pydantic import Field

from quantflux_exec.broker import BrokerError
from quantflux_exec.daybroker import Opening, book_of
from quantflux_exec.ledger import Ledger
from quantflux_research.backtest import RESAMPLES, TRADING_DAYS, Interval, resample
from quantflux_research.decide import Strict

FIRST_LOOK = 126
LOOK_EVERY = 63
# How sure an interval is, in percent.
LEVEL = Decimal(99)

Verdict = Literal["better", "worse", "no difference shown", "too early"]


class Contest(Strict):
    """The `compete` part of loop/owner/settings.yaml."""

    # Strategies that the others are measured against, by ID.
    index: str
    bar: str
    # A strategy goes once it has lost this share of its opening cash.
    drop_loss_pct: Decimal = Field(gt=0, lt=100)


class Track(NamedTuple):
    """One account's value at each close, from its opening cash on."""

    cash: float
    marks: dict[date, float]
    # Why the loop has dropped it, once it has. That is for good.
    dropped: str | None = None


class Pair(NamedTuple):
    verdict: Verdict
    days: int
    # Yearly difference of mean daily returns, as a fraction, with its interval.
    difference: Interval | None


def track_of(ledger: Ledger) -> Track:
    marks = book_of(ledger).marks
    said = [event["payload"]["dropped"] for event in ledger.events("decision")]
    return Track(
        float(Opening(ledger).cash),
        {day: float(value) for day, value in marks.items()},
        next((why for why in said if why), None),
    )


def daily(track: Track, days: Sequence[date]) -> list[float]:
    """Returns over sessions both accounts have, each from the close before."""
    values = [track.marks[day] for day in days]
    return [b / a - 1 for a, b in zip(values, values[1:], strict=False)]


def looks_at(days: int) -> int:
    """How many sessions the newest look holds, or 0 before the first."""
    if days < FIRST_LOOK:
        return 0
    return FIRST_LOOK + (days - FIRST_LOOK) // LOOK_EVERY * LOOK_EVERY


def interval_of(differences: list[float]) -> Interval:
    """The yearly mean of daily differences, with its block-bootstrap interval."""
    rng, n = random.Random(0), len(differences)
    drawn = sorted(
        statistics.fmean([differences[i] for i in resample(rng, n)])
        for _ in range(RESAMPLES)
    )
    tail = float((100 - LEVEL) / 200)
    low = drawn[int(tail * (RESAMPLES - 1))]
    high = drawn[math.ceil((1 - tail) * (RESAMPLES - 1))]
    mean = statistics.fmean(differences)
    return Interval(
        estimate=mean * TRADING_DAYS, low=low * TRADING_DAYS, high=high * TRADING_DAYS
    )


def judge(one: Track, other: Track) -> Pair:
    """One account against another at the newest look."""
    shared = sorted(one.marks.keys() & other.marks.keys())
    size = looks_at(len(shared) - 1)
    if not size:
        return Pair("too early", max(0, len(shared) - 1), None)
    days = shared[: size + 1]
    gaps = [a - b for a, b in zip(daily(one, days), daily(other, days), strict=True)]
    found = interval_of(gaps)
    verdict: Verdict = "no difference shown"
    if found.low > 0:
        verdict = "better"
    elif found.high < 0:
        verdict = "worse"
    return Pair(verdict, size, found)


class Standing(NamedTuple):
    strategy_id: str
    made: float  # since the opening, as a fraction
    against_index: Pair | None
    against_bar: Pair | None
    # Why it goes, in words that name no number of the owner's.
    drop: str | None
    earned: bool


def standings(contest: Contest, tracks: Mapping[str, Track]) -> list[Standing]:
    """Every account against both bars, and what the declared rules say of it.

    Against a bar without an account nobody is judged. The loss limit holds without one.
    """
    found = []
    for name, track in sorted(tracks.items()):
        last = track.marks[max(track.marks)] if track.marks else track.cash
        made = last / track.cash - 1
        # At any close, one nobody looked at included.
        lowest = min(track.marks.values(), default=track.cash) / track.cash - 1
        pairs = {
            rival: judge(track, tracks[rival])
            if rival != name and rival in tracks
            else None
            for rival in (contest.index, contest.bar)
        }
        is_bar = name in pairs
        index, bar = pairs[contest.index], pairs[contest.bar]
        drop = track.dropped
        if (
            drop is None
            and not is_bar
            and lowest <= -float(contest.drop_loss_pct) / 100
        ):
            drop = "it reached the declared loss"
        elif drop is None and not is_bar and bar is not None and bar.verdict == "worse":
            drop = "it is worse than the owner's rule"
        won = [pair is not None and pair.verdict == "better" for pair in (index, bar)]
        found.append(Standing(name, made, index, bar, drop, drop is None and all(won)))
    return found


def tracks_in(accounts: Path) -> dict[str, Track]:
    """Every account the loop has opened and whose ledger can be read."""
    found = {}
    for path in sorted(accounts.glob("*")):
        try:
            found[path.name] = track_of(Ledger(path))
        except (ArithmeticError, KeyError, TypeError, ValueError, BrokerError):
            continue  # not opened yet, or its own evening halts and says so
    return found


def _pair(name: str, pair: Pair | None) -> str:
    if pair is None:
        return f"  against {name}: it is that one, or that one has no account"
    if pair.difference is None:
        return f"  against {name}: {pair.verdict}, {pair.days} of {FIRST_LOOK} sessions"
    gap = pair.difference
    return (
        f"  against {name}: {pair.verdict} at {pair.days} sessions, "
        f"{gap.estimate:+.0%} a year ({gap.low:+.0%} to {gap.high:+.0%})"
    )


def render(found: list[Standing]) -> str:
    """For the owner, in a shell of their own. Never for the public log."""
    lines = [f"{len(found)} tried so far: the more, the likelier one wins by luck."]
    for item in found:
        words = item.drop or ("earned more money" if item.earned else "goes on")
        lines.append(f"{item.strategy_id}: {item.made:+.1%} so far; {words}")
        lines.append(_pair("the index fund", item.against_index))
        lines.append(_pair("your rule", item.against_bar))
    return "\n".join(lines)
