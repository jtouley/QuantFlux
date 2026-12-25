"""A strategy that rotates and is stopped out, followed through the real gateway.

Each morning's decision is the backtester's own from the close before. The orders go
one at a time, late in the day, through the gate, the confirmation and the adapter.
"""

import random
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from alpaca_fake import flatten
from eval_fixtures import Row, write_mart
from exec_fixtures import place, result_file
from paper_weeks import HISTORY, LAST, WEEKS, Weeks, at, judge
from rehearsal_fixtures import strategy_file

from quantflux_exec.models import Strategy
from quantflux_exec.reconcile import acknowledge, reconciliation_state
from quantflux_research.backtest import Costs, Signal, rebalance_days, signal_targets
from quantflux_research.calendar import sessions
from quantflux_research.features import Bar, Bars, FeatureContext
from quantflux_research.held import Facts, held_returns
from quantflux_research.scorecard import render
from quantflux_research.tracking import _joined

NAMES = ("ACME", "BOLT", "CORK", "DUNE", "MKTX")
SIGNAL = {"feature": "momentum", "params": {"lookback_days": 5}, "count": 2}
CRASH = WEEKS[17]


def closes(seed: int = 5) -> dict[str, dict[date, Decimal]]:
    """Random walks. The stocks held on the day of the crash lose a quarter."""
    rng, found = random.Random(seed), {}
    for name in NAMES:
        price, found[name] = 60.0, {}
        for day in sessions(HISTORY[0], LAST):
            price *= 1 + rng.gauss(0.0005, 0.008)
            price *= 0.75 if day == CRASH and name in ("ACME", "CORK") else 1
            found[name][day] = Decimal(f"{price:.2f}")
    return found


CLOSES = closes()


class Book(Weeks):
    """The fake account with several stocks, and a person who follows the strategy."""

    share = Decimal("0.97")

    def __init__(self, root: Path, monkeypatch) -> None:
        super().__init__(root, monkeypatch)
        text = strategy_file(
            HISTORY[10], HISTORY[-10], NAMES[:-1], signal=SIGNAL, rebalance="weekly"
        )
        path = self.strategies / "swing.yaml"
        path.write_text(yaml.safe_dump(text))
        self.gateway.strategies = {
            "swing": Strategy(
                id="swing", asset_classes={"stock"}, universe=set(NAMES[:-1])
            )
        }
        self.start()
        bars = Bars(
            {n: [Bar(d, float(p)) for d, p in CLOSES[n].items()] for n in NAMES}
        )
        calendar = [HISTORY[-1], *WEEKS]
        self.decisions = rebalance_days(calendar, "weekly") | {calendar[0]}
        self.picks = signal_targets(
            bars,
            frozenset(NAMES[:-1]),
            Signal.model_validate(SIGNAL),
            FeatureContext(bars=bars),
        )
        self.before, self.wanted = HISTORY[-1], []
        self.stopped = 0

    def worth(self) -> Decimal:
        held = (self.fake._held(n) * p for n, p in self.fake.prices.items())
        return self.fake.cash + sum(held)

    def dawn(self, day: date) -> None:
        """The last close is known, and the owner reconciles."""
        self.fake.account_changes["last_equity"] = str(self.worth())
        self.day, self.price = day, CLOSES["ACME"][day]
        self.clock.now = at(day, 9, 30)
        self.reconcile()
        for item in reconciliation_state(self.ledger).unacknowledged:
            acknowledge(self.ledger, item, "seen", self.clock())
        now = {"state": "calm", "as_of": self.clock.now.isoformat()}
        self.regime = result_file(self.root, "get_regime", now)
        self.fake.prices = {name: CLOSES[name][day] for name in NAMES[:-1]}

    def stops(self) -> None:
        """The market reaches the stops during the day."""
        self.clock.now = at(self.day, 11)
        for item in self.fake.orders:
            if item["type"] != "stop" or item["status"] != "new":
                continue
            if self.fake.prices[item["symbol"]] <= Decimal(item["stop_price"]):
                self.fake.fill(item, price=item["stop_price"])
                self.wanted = [w for w in self.wanted if w != item["symbol"]]
                self.stopped += 1

    def follow(self) -> None:
        """Before the close: sell what was dropped, then buy what is new."""
        self.clock.now = at(self.day, 15, 40)
        held = [name for name in self.fake.prices if self.fake._held(name)]
        for name in held:
            if name not in self.wanted:
                order = flatten(str(self.fake._held(name)))
                order = order.model_copy(update={"underlying": name})
                assert place(self.gateway, self.regime, order).placed
        size = self.worth() * self.share / SIGNAL["count"]
        for name in self.wanted:
            if name not in held:
                self._enter(name, size)

    def _enter(self, name: str, size: Decimal) -> None:
        self.price = self.fake.prices[name]
        size = min(size, self.fake.cash * Decimal("0.99"))
        stop = (self.price * Decimal("0.9")).quantize(Decimal("0.01"))
        try:
            self.buy(int(size / self.price), underlying=name, attached_stop=stop)
        except (
            AssertionError
        ) as refused:  # by the gate. The person tries again tomorrow
            assert "daily_loss" in str(refused) or "drawdown" in str(refused)

    def play(self) -> None:
        for day in WEEKS:
            self.dawn(day)
            if self.before in self.decisions:
                self.wanted = list(self.picks(self.before))
            self.stops()
            self.follow()
            self.before = day


@pytest.fixture
def lake(tmp_path, monkeypatch) -> Path:
    limits = Weeks.limits
    loss = limits.loss.model_copy(update={"max_drawdown_pct": Decimal(40)})
    wash = limits.wash_sale.model_copy(update={"advisory": True})
    changed = limits.model_copy(update={"loss": loss, "wash_sale": wash})
    monkeypatch.setattr(Weeks, "limits", changed)
    rows = [
        Row(name, day, float(price), raw_close=float(price))
        for name in NAMES
        for day, price in CLOSES[name].items()
    ]
    write_mart(tmp_path, rows)
    return tmp_path


def test_a_faithful_follower_passes(lake, monkeypatch) -> None:
    book = Book(lake, monkeypatch)
    book.play()
    assert book.stopped >= 1
    card = judge(lake)
    assert card.verdict == "passed", render(card)
    assert card.evidence.entries > 6
    assert len(card.evidence.stopped) == book.stopped
    # Without the stops the backtest would be another one.
    assert abs(card.comparison.undisturbed - card.comparison.backtest.estimate) > 0.02


def test_a_follower_at_half_size_fails(lake, monkeypatch) -> None:
    monkeypatch.setattr(Book, "share", Decimal("0.5"))
    Book(lake, monkeypatch).play()
    card = judge(lake)
    assert card.verdict == "failed", render(card)
    assert any("40% of an idle account's" in line for line in card.failures)


# The book the account is compared with -----------------------------------------------

DAYS = sessions(date(2026, 9, 8), date(2026, 9, 14))
FREE = {"slippage_bps": 5, "default_half_spread_bps": 0}


NO_FACTS = Facts()


def returns(prices: dict[str, list[float]], wanted: dict, facts=NO_FACTS):
    bars = Bars(
        {
            n: [Bar(d, p) for d, p in zip(DAYS, ps, strict=True)]
            for n, ps in prices.items()
        }
    )
    decide = lambda day: dict(wanted[day])  # noqa: E731
    return held_returns(bars, DAYS, decide, set(wanted), Costs(**FREE), facts)


def test_it_buys_at_the_next_close_and_does_not_trim() -> None:
    both = {"A": 0.5, "B": 0.5}
    found, held = returns(
        {"A": [1, 1, 2, 2, 2], "B": [1, 1, 1, 1, 2]}, {DAYS[0]: both, DAYS[2]: both}
    )
    cost = 1 / 1.001
    assert found[0] == pytest.approx(cost - 1)
    assert found[1] == pytest.approx(0.5)  # A doubled, and is kept whole after it
    assert found[3] == pytest.approx(1 / 3)
    assert held == 4


def test_a_stop_and_a_lock_are_taken_over() -> None:
    prices = {"A": [1, 1, 0.5, 1, 1]}
    facts = Facts(stopped={DAYS[2]: {"A": 1.8}})
    found, held = returns(prices, {DAYS[0]: {"A": 1.0}}, facts)
    assert found[1] == pytest.approx(0.9 * 0.999 - 1)
    assert found[2:] == [0, 0] and held == 1
    late, held = returns(
        prices, {DAYS[0]: {"A": 1.0}}, Facts(locked={DAYS[1], DAYS[2]})
    )
    assert late[:2] == [0, 0] and late[2] < 0 and held == 2


def test_a_ticker_that_passes_to_another_company_is_sold_at_its_last_close() -> None:
    # The index restarts at 1 for the new company: 50 to 1 is not a return.
    prices, new = [40, 40, 50, 1, 2], DAYS[3]
    bars = [
        Bar(d, p, series=new if d >= new else DAYS[0])
        for d, p in zip(DAYS, prices, strict=True)
    ]
    found, held = held_returns(
        Bars({"A": bars}),
        DAYS,
        lambda day: {"A": 1.0},
        {DAYS[0]},
        Costs(**FREE),
        Facts(),
    )
    assert found[1] == pytest.approx(0.25)
    assert found[2] == pytest.approx(0.999 - 1)  # the cost of selling, nothing else
    assert found[3] == 0 and held == 2  # and the new company is not bought


def test_a_stock_that_stops_trading_is_sold_and_a_day_without_a_price_is_not() -> None:
    def run(days: list[int]) -> tuple[list[float], int]:
        bars = Bars({"A": [Bar(DAYS[i], 10.0 + i) for i in days]})
        pick = {"A": 1.0}
        return held_returns(
            bars, DAYS, lambda _: dict(pick), {DAYS[0]}, Costs(**FREE), Facts()
        )

    gone, held = run([0, 1, 2])
    assert gone[2] == pytest.approx(0.999 - 1) and held == 2
    halted, held = run([0, 1, 2, 4])
    assert halted[2] == 0 and halted[3] == pytest.approx(14 / 12 - 1) and held == 4


def test_a_renamed_stock_keeps_its_history() -> None:
    day, later = DAYS[2], DAYS[4]
    bars = Bars(
        {
            "OLD": [Bar(d, 4.0, series=DAYS[0]) for d in DAYS[:2]],
            "NEW": [Bar(d, 1.0, series=day) for d in DAYS[2:4]]
            + [Bar(later, 1.0, series=later)],
        }
    )
    change = SimpleNamespace(
        kind="name_change", from_instrument="OLD", to_instrument="NEW", at=at(day, 8)
    )
    raw = {(DAYS[1], "OLD"): 20.0, (day, "NEW"): 22.0}
    joined = _joined(bars, SimpleNamespace(changes=(change,)), raw)
    found = joined.tail("OLD", DAYS[3], 9)
    assert [bar.close for bar in found] == pytest.approx([4, 4, 4.4, 4.4])
    assert joined.series_end("OLD", DAYS[0]) == DAYS[3]
    # A later break in the new ticker's own prices is still a break.
    assert len(joined.tail("OLD", later, 9)) == 1
