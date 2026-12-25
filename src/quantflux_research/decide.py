"""What a strategy wants after a close: one place for every caller.

The evening loop (`loop`), its backtest (`dayrun`) and the book a paper account is
compared with (`held`) all ask here, so none of them can hold a rule of its own. A
decision reads closes up to its day and the account as it stands, and nothing else.

Three kinds of strategy:

- `ranked`: the backtester's own. At each rebalance it picks by a feature, sells what
  was dropped and buys what is new, in equal parts. Its short legs are sold short.
- `threshold`: a fixed list. Buy when a close is so far under its highest close of the
  last days, sell at a profit target, with an optional stop and time limit.
- `hold`: buy a list once and keep it. An index fund to be measured against.

Another kind, such as an option, is a new class with a `plan`.
"""

import hashlib
from collections.abc import Collection, Mapping
from datetime import date
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal, NamedTuple, Protocol

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from quantflux_research.backtest import (
    Research,
    load_strategy,
    signed_targets,
    tradable,
)
from quantflux_research.calendar import sessions
from quantflux_research.features import Bars, FeatureContext

# Long enough to hold the next session after any closure.
NEXT_SESSION_WITHIN = 10
FROM_PRICES = frozenset({"momentum", "reversal", "volatility", "distance_from_high"})


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Held(NamedTuple):
    """A position as a decision may see it: prices in today's shares."""

    opened_on: date
    last_entry: float
    entries: int
    short: bool


class View(NamedTuple):
    """Everything a decision may read. `bars` hold nothing after `day`."""

    day: date
    bars: Bars
    held: Mapping[str, Held]
    # Traded closes of the day, of the stocks that traded.
    closes: Mapping[str, float]
    # Stocks stopped out since the last decision.
    stopped: Collection[str]
    # What the last decision left to remember, and None before the first.
    memory: tuple[str, ...] | None
    # The session of the last decision, and None before the first.
    decided_on: date | None


class Plan(NamedTuple):
    sell: tuple[str, ...]
    # Shares of the account to put into each stock, best first. Below zero is a short.
    buy: tuple[tuple[str, float], ...]
    memory: tuple[str, ...]


def _tradable(view: View, symbol: str) -> bool:
    """Whether it traded that day, and what a trade in it costs is known."""
    return symbol in view.closes and tradable(view.bars.on(symbol, view.day))


def _jumped(view: View, symbol: str) -> bool:
    """Whether a stock moved as if by a split in the last sessions: no reason to buy."""
    bars = view.bars.tail(symbol, view.day, WAIT_FOR_A_SPLIT + 1)
    moves = (two.close / one.close for one, two in pairwise(bars))
    return any(not JUMP[0] < move < JUMP[1] for move in moves)


def rotate(
    wanted: Mapping[str, float], held: Collection[str]
) -> tuple[tuple[str, ...], tuple[tuple[str, float], ...]]:
    """What to sell and what to buy whole. A stock held and still wanted is left."""
    sell = tuple(sorted(set(held) - wanted.keys()))
    buy = tuple((name, share) for name, share in wanted.items() if name not in held)
    return sell, buy


# A move outside these looks like a split the vendor has not listed yet. For so many
# sessions it is not believed.
JUMP = (0.6, 1.7)
WAIT_FOR_A_SPLIT = 3
PERIODS = ("daily", "weekly", "monthly")


def _check_period(every: object) -> None:
    whole = isinstance(every, int) and not isinstance(every, bool) and every > 0
    if not whole and every not in PERIODS:
        raise ValueError(
            "The loop rebalances daily, weekly, monthly or every so many sessions"
        )


def ends_period(day: date, every: str) -> bool:
    """Whether a session is the last of its week or month, by the exchange's calendar.

    The backtester takes the last session of each period in its own calendar
    (`rebalance_days`). An evening does not know its future sessions from prices, but
    the calendar does.
    """
    if every not in PERIODS:
        raise ValueError("Not a period that ends by the calendar")
    if every == "daily":
        return True
    following = next_session(day)
    if every == "weekly":
        return day.isocalendar()[:2] != following.isocalendar()[:2]
    return (day.year, day.month) != (following.year, following.month)


def next_session(day: date) -> date:
    last = date.fromordinal(day.toordinal() + NEXT_SESSION_WITHIN)
    return sessions(date.fromordinal(day.toordinal() + 1), last)[0]


class Rule(Protocol):
    # Every stock a decision may name, and how it leaves a position it holds.
    symbols: frozenset[str]
    target_pct: float | None
    stop_pct: float | None
    # A short always has a stop: the gate lets none go without.
    short_stop_pct: float | None

    def plan(self, view: View) -> Plan: ...


class Ranked:
    """The backtester's ranked strategy, on the one variant its file names.

    What it wants, and from when, is in its memory: the session of the last rebalance,
    then each stock with its share of the account.
    """

    target_pct = stop_pct = None

    def __init__(
        self,
        universe: frozenset[str],
        research: Research,
        short_stop_pct: float | None = None,
    ) -> None:
        if research.grid:
            raise ValueError(
                "The loop trades one variant: write the one you chose as the signal, "
                "and take the grid out"
            )
        if research.signal.feature not in FROM_PRICES:
            # Without its data a feature can read as zero for every stock, and the
            # evening's job loads prices only.
            raise ValueError("The loop trades signals made from prices only")
        if bool(research.signal.short) != (short_stop_pct is not None):
            raise ValueError("`loop: short_stop_pct` goes with short legs, and only so")
        _check_period(research.rebalance)
        self.symbols, self.research = universe, research
        self.short_stop_pct = short_stop_pct

    def _due(self, view: View) -> bool:
        """At a rebalance, or on the first evening after one that nobody ran."""
        if not view.memory or view.decided_on is None:
            return True
        every = self.research.rebalance
        if isinstance(every, int):
            before = date.fromisoformat(view.memory[0])
            return len(sessions(before, view.day)) > every
        since = date.fromordinal(view.decided_on.toordinal() + 1)
        return any(ends_period(day, every) for day in sessions(since, view.day))

    def _picks(self, view: View) -> dict[str, float]:
        jumped = {name for name in self.symbols if _jumped(view, name)}
        known = self.symbols - (jumped - view.held.keys())
        context = FeatureContext(bars=view.bars, lake=None)
        signal = self.research.signal
        return signed_targets(view.bars, known, signal, context)(view.day)

    def plan(self, view: View) -> Plan:
        if self._due(view):
            on, wanted = view.day.isoformat(), self._picks(view)
        else:
            on, *names = view.memory
            pairs = (item.split("=") for item in names)
            wanted = {n: float(part) for n, part in pairs if n not in view.stopped}
        # What is held the wrong way round leaves tonight and comes back tomorrow.
        wrong = {
            name
            for name, item in view.held.items()
            if name in wanted and item.short != (wanted[name] < 0)
        }
        gone, buy = rotate(wanted, view.held)
        buy = tuple(item for item in buy if not _jumped(view, item[0]))
        sell = tuple(sorted({*gone, *wrong}))
        return Plan(sell, buy, (on, *(f"{n}={part!r}" for n, part in wanted.items())))


class Threshold(Strict):
    """Buy a fall in a fixed list, sell a rise."""

    kind: Literal["threshold"]
    symbols: frozenset[str] = Field(min_length=1)
    # Buy when the close is at least this far under the highest close of the last days.
    fall_pct: float = Field(gt=0, lt=100)
    high_days: int = Field(gt=1, le=2520)
    # Sell this far above the average price paid.
    target_pct: float = Field(gt=0, le=1000)
    # Sell this far under each entry's own limit price.
    stop_pct: float | None = Field(default=None, gt=0, lt=100)
    # Sell after this many sessions, counted from the last entry.
    max_days: int | None = Field(default=None, gt=0)
    # Buy more of the same fall this many times, each time it has fallen this much
    # further under the last price paid.
    max_adds: int = Field(default=0, ge=0, le=20)
    add_fall_pct: float | None = Field(default=None, gt=0, lt=100)
    max_held: int = Field(gt=0, le=100)

    @property
    def short_stop_pct(self) -> None:
        return None

    @model_validator(mode="after")
    def adds_need_a_step(self) -> "Threshold":
        if (self.max_adds > 0) != (self.add_fall_pct is not None):
            raise ValueError("max_adds and add_fall_pct come together")
        return self

    def _fall(self, view: View, symbol: str) -> float | None:
        bars = view.bars.tail(symbol, view.day, self.high_days)
        if len(bars) < self.high_days or bars[-1].day != view.day:
            return None
        return 100 * (1 - bars[-1].close / max(bar.close for bar in bars))

    def _too_old(self, view: View, held: Held) -> bool:
        if self.max_days is None:
            return False
        return len(sessions(held.opened_on, view.day)) >= self.max_days

    def _adds(self, view: View, symbol: str, held: Held) -> bool:
        if held.entries > self.max_adds or not _tradable(view, symbol):
            return False
        return view.closes[symbol] <= held.last_entry * (1 - self.add_fall_pct / 100)

    def plan(self, view: View) -> Plan:
        old = {name for name, item in view.held.items() if self._too_old(view, item)}
        kept = {name: item for name, item in view.held.items() if name not in old}
        part = 1 / (self.max_held * (1 + self.max_adds))
        more = [name for name in sorted(kept) if self._adds(view, name, kept[name])]
        falls = {
            name: self._fall(view, name) for name in self.symbols - view.held.keys()
        }
        fallen = [
            name
            for name, fall in falls.items()
            if fall is not None
            and fall >= self.fall_pct
            and _tradable(view, name)
            and not _jumped(view, name)
        ]
        # The deepest fall first, and by name where two are alike.
        fallen.sort(key=lambda name: (-falls[name], name))
        room = max(0, self.max_held - len(view.held))
        buy = tuple((name, part) for name in [*more, *fallen[:room]])
        return Plan(tuple(sorted(old)), buy, ())


class Hold(Strict):
    """Buy a list once, in equal parts, and keep it."""

    kind: Literal["hold"]
    symbols: frozenset[str] = Field(min_length=1)

    @property
    def target_pct(self) -> None:
        return None

    @property
    def stop_pct(self) -> None:
        return None

    @property
    def short_stop_pct(self) -> None:
        return None

    def plan(self, view: View) -> Plan:
        wanted = dict.fromkeys(sorted(self.symbols), 1 / len(self.symbols))
        return Plan((), rotate(wanted, view.held)[1], ())


class Own(Strict):
    """The `loop` section of a ranked strategy's file."""

    # Buy a short back this far above the limit it was sold at.
    short_stop_pct: float | None = Field(default=None, gt=0, le=1000)


KINDS: dict[str, type[BaseModel]] = {"threshold": Threshold, "hold": Hold}


class Loaded(NamedTuple):
    id: str
    sha256: str
    rule: Rule
    path: Path


def load_rule(path: Path) -> Loaded:
    """A strategy file as the loop trades it. Ranked, unless its `research` says."""
    raw = path.read_bytes()
    body: Any = yaml.safe_load(raw)
    sha = hashlib.sha256(raw).hexdigest()
    research = body.get("research") or {}
    kind = research.get("kind", "ranked")
    if kind == "ranked":
        strategy, sha = load_strategy(path)
        own = Own.model_validate(body.get("loop") or {})
        rule: Rule = Ranked(strategy.universe, strategy.research, own.short_stop_pct)
        return Loaded(strategy.id, sha, rule, path)
    if kind not in KINDS:
        raise ValueError("A strategy is ranked, threshold or hold")
    if body.get("id") != path.stem:
        raise ValueError("Strategy filename does not match its id")
    rule = KINDS[kind].model_validate(research)
    if not rule.symbols <= frozenset(body["universe"]):
        raise ValueError("The gate knows only the symbols in a strategy's universe")
    return Loaded(path.stem, sha, rule, path)
