"""Shorts in the day book: its own rules, and the same money as the backtester's."""

import random
from datetime import date
from decimal import Decimal as D

import pytest
from daybook_fixtures import bar, day, flat, sent, session

from quantflux_exec.daybook import DayBook
from quantflux_research.backtest import Costs, Series
from quantflux_research.dayrun import margin_rules
from quantflux_research.features import Bar, Bars
from quantflux_research.short_book import Book
from quantflux_research.shorting import shorting
from quantflux_research.trading_costs import trading_costs

RULES = margin_rules()
FEE = RULES.fee
COST = {"cost_bps": D("12.4"), "next_cost_bps": D("12.4")}


def book(*items, cash=10_000) -> DayBook:
    found = DayBook(cash=D(cash), margin=RULES)
    found.settle(session(0, ACME=flat(100)))
    for item in items:
        found.send(item) if hasattr(item, "order") else found.settle(item)
    return found


SHORT = {"symbol": "ACME", "side": "sell", "limit": 99, "stop": 120}


@pytest.mark.parametrize(
    ("ohlc", "paid"),
    [
        ((100, 101, 90, 95), [100]),  # at the open, over the limit
        ((98, 99.5, 90, 95), [99]),  # it came up to the limit
        ((98, 98.5, 90, 95), []),  # it never did: missed
        ((100, 125, 90, 95), [100, 120]),  # sold and stopped out the same day
        ((130, 135, 90, 95), [130, 130]),  # opened past its own stop
    ],
)
def test_a_short_entry(ohlc, paid) -> None:
    found = book(sent(1, "e", **SHORT), session(1, ACME=bar(*ohlc)))
    assert [fill.price for fill in found.fills] == [D(str(p)) for p in paid]


@pytest.mark.parametrize(
    ("ohlc", "paid"),
    [
        ((100, 119, 81, 105), []),
        ((100, 121, 95, 105), [120]),  # the stop
        ((130, 131, 95, 105), [130]),  # a gap past it buys at the open
        ((100, 105, 79, 90), [80]),  # the target, below
        ((75, 76, 70, 72), [75]),  # a gap past the target too
        ((100, 121, 79, 105), [120]),  # both in one day: the stop came first
    ],
)
def test_a_stop_and_a_target_of_a_short(ohlc, paid) -> None:
    found = book(
        sent(1, "e", **SHORT),
        session(1, ACME=flat(100)),
        sent(2, "t", kind="exit", side="buy", limit=80),
        session(2, ACME=bar(*ohlc)),
    )
    assert [fill.price for fill in found.fills][1:] == [D(p) for p in paid]
    assert ("ACME" in found.held) == (not paid)
    if paid:
        assert found.open() == []


def held(*rest, quantity=50, **more) -> DayBook:
    """Fifty shares sold short at 100, on an account of 10,000."""
    entry = sent(1, "e", **(SHORT | {"quantity": quantity, "stop": 10_000}))
    return book(entry, session(1, ACME=flat(100)), *rest, **more)


def test_the_fee_the_dividend_and_the_split() -> None:
    assert held(session(2, ACME=flat(100))).equity == pytest.approx(
        10_000 - 5_000 * FEE
    )
    # Over a weekend, three nights.
    weekend = held(session(4, ACME=flat(100))).equity
    assert weekend == pytest.approx(10_000 - 15_000 * FEE)
    paid = held(session(2, ACME=flat(98, dividend=2)))
    assert paid.equity == pytest.approx(10_000 - 5_000 * FEE)
    split = held(session(2, ACME=flat(25, split=4)))
    assert split.held["ACME"].quantity == -200
    assert split.equity == pytest.approx(10_000 - 5_000 * FEE)
    assert (split.open("stop")[0].quantity, split.open("stop")[0].price) == (200, 2500)


def test_what_a_short_was_sold_for_buys_nothing() -> None:
    found = held()
    assert (found.cash, found.free_cash) == (15_000, 10_000)
    found.send(sent(2, "l", quantity=101, limit=101, symbol="BOLT"))
    found.settle(session(2, ACME=flat(100), BOLT=flat(100)))
    assert found.orders["l"].status == "rejected"


def test_a_broken_margin_buys_back_at_the_days_high_and_not_at_its_close() -> None:
    found = held(session(2, ACME=bar(100, 260, 100, 100)))
    assert found.fills[-1].price == 260 and not found.held and found.open() == []
    assert found.forced == [day(2)] and found.ended_on is None
    # A stop below that high has ended it before.
    stopped = book(
        sent(1, "e", **(SHORT | {"quantity": 50})),
        session(1, ACME=flat(100)),
        session(2, ACME=bar(100, 260, 100, 100)),
    )
    assert stopped.fills[-1].price == 120 and stopped.forced == []


def test_an_account_worth_nothing_stays_that_way() -> None:
    found = held(session(2, ACME=bar(100, 400, 100, 100)))
    assert found.ended_on == day(2) and found.equity == 0 and found.open() == []
    found.send(sent(3, "again", limit=101))
    found.settle(session(3, ACME=flat(100)))
    assert found.equity == 0 and found.orders["again"].status == "rejected"


@pytest.mark.parametrize(("last", "paid"), [(50, 100), (130, 130)])
def test_a_stock_that_goes_while_short_is_never_a_win(last, paid) -> None:
    other = flat(7, new_series=True)
    for after in ([session(3, ACME=other)], [session(n) for n in range(3, 8)]):
        found = held(session(2, ACME=flat(last)), *after)
        assert found.fills[-1].price == paid and not found.held


def test_one_stock_is_held_one_way_and_a_long_account_sells_nothing_short() -> None:
    found = held(sent(2, "l", limit=101), session(2, ACME=flat(100)))
    assert found.orders["l"].status == "rejected"
    with pytest.raises(ValueError, match="nothing short"):
        DayBook(cash=D(1)).send(sent(1, "e", **SHORT))


def beside(*rest, short, long=99) -> DayBook:
    """A short in ACME beside a long in BOLT, both at 100, from the first session."""
    return book(
        sent(1, "s", **(SHORT | short)),
        sent(1, "l", quantity=long, limit=101, symbol="BOLT"),
        *rest,
    )


ENTERED = session(1, ACME=flat(100), BOLT=flat(100))


@pytest.mark.parametrize("how", ["stop", "flatten"])
def test_an_account_below_zero_ends_though_no_short_is_left(how) -> None:
    gap = session(2, ACME=flat(400), BOLT=flat(100))
    leaves = [sent(2, "f", kind="flatten", side="buy", quantity=80)]
    found = beside(
        ENTERED, *(leaves if how == "flatten" else []), gap, short={"quantity": 80}
    )
    assert found.ended_on == day(2) and found.equity == 0
    found.settle(session(3, ACME=flat(100), BOLT=flat(300)))
    assert found.equity == 0


@pytest.mark.parametrize("opened", [99, 98])
def test_a_short_sold_during_the_day_meets_that_days_high(opened) -> None:
    wild = session(1, ACME=bar(opened, 135, 97, 98), BOLT=flat(100))
    found = beside(wild, short={"quantity": 99, "stop": 138})
    assert found.forced == [day(1)] and "ACME" not in found.held
    assert found.equity == 10_000 - 99 * 36
    assert (day(1), "ACME") in found.stopped


@pytest.mark.parametrize(
    ("entry", "price"),
    [
        ({"side": "sell", "limit": 100, "stop": 120}, bar(99, 121, 99, 99)),
        ({"side": "buy", "limit": 100, "stop": 80}, bar(101, 101, 79, 101)),
    ],
)
def test_a_loss_of_the_day_counts_in_that_days_margin(entry, price) -> None:
    # ACME alone keeps its margin at 113.9. With the 1,000 lost on BOLT it does not.
    nearly = bar(100, D("113.9"), 100, 100)
    alone = held(session(2, ACME=nearly), quantity=200)
    assert alone.forced == []
    found = held(
        sent(2, "b", symbol="BOLT", quantity=50, **entry),
        session(2, ACME=nearly, BOLT=price),
        quantity=200,
    )
    assert found.forced == [day(2)] and found.held == {}
    left = 10_000 - 1_000 - 200 * (100 * FEE + D("13.9"))
    assert abs(found.equity - left) < D("1e-6")


def test_what_is_owed_at_the_open_is_not_spent_that_morning() -> None:
    found = held(sent(2, "l", quantity=99, limit=101, symbol="BOLT"))
    found.settle(session(2, ACME=flat(180), BOLT=flat(100)))
    assert found.orders["l"].status == "rejected"


def test_a_forced_cover_of_a_stock_without_a_price_is_no_win() -> None:
    found = beside(
        sent(1, "c", **(SHORT | {"symbol": "CORK", "quantity": 20, "stop": 9_000})),
        session(1, ACME=flat(100), BOLT=flat(100), CORK=flat(100)),
        session(2, ACME=flat(100), BOLT=flat(100), CORK=flat(20)),
        session(3, ACME=bar(100, 180, 100, 100), BOLT=flat(100)),
        short={"quantity": 60, "stop": 9_000},
    )
    paid = {f.instrument: f.price for f in found.fills if "margin" in f.fill_id}
    assert paid == {"ACME": 180, "CORK": 100}


# The same money as the backtester ----------------------------------------------


def cost(close: float) -> D:
    """As the backtester works it out: the half-spread's floor counts at low prices."""
    return D(str(trading_costs().half_spread(1e9, close, "high"))) + 5


def paths(seed: int):
    """Three stocks: flat on the day they are traded, wild after it, some split."""
    rng, found, last, index = random.Random(seed), {}, {}, {}
    for number in range(16):
        for name in ("ACME", "BOLT", "CORK"):
            if number < 2:
                last.setdefault(name, rng.choice([8.0, 30.0, 300.0]))
                index[name] = 1.0
                found[number, name] = ([last[name]] * 4, 1, index[name])
                continue
            split = rng.choice([1, 1, 1, 1, 1, 2, 0.1])
            opened = last[name] / split * (1 + rng.gauss(0, 0.05))
            close = max(0.05, opened * (1 + rng.gauss(0, 0.12)))
            high = max(opened, close) * (1 + abs(rng.gauss(0, 0.15)))
            low = min(opened, close) * 0.95
            values = [round(v, 6) for v in (opened, high, low, close)]
            index[name] *= values[3] * split / last[name]
            last[name] = values[3]
            found[number, name] = (values, split, index[name])
    return found


def their_book(market) -> Book:
    """The backtester's account over the same days, before its first trade."""
    series: dict[str, list[Bar]] = {}
    for (number, name), ((_, high, low, close), _, index) in market.items():
        found = Bar(
            day=day(number),
            close=index,
            raw_close=close,
            raw_high=high,
            raw_low=low,
            dollar_volume=1e9,
            series=date(2020, 1, 1),
        )
        series.setdefault(name, []).append(found)
    rules, costs = shorting(), Costs(slippage_bps=5)
    kept = Series([], [])
    theirs = Book(Bars(series), costs, "high", rules.judge_fee, rules, kept)
    theirs.cash = 100_000.0
    return theirs


def our_session(market, number: int):
    return session(
        number,
        **{
            name: bar(
                *map(str, prices),
                split=str(split),
                cost_bps=None,
                next_cost_bps=cost(prices[3]),
            )
            for (at, name), (prices, split, _) in market.items()
            if at == number
        },
    )


def opening_order(name: str, part: float, price: float):
    order = {"quantity": int(100_000 * abs(part) / price), "limit": price}
    if part < 0:
        order |= {"stop": round(price * 1e6, 2), "side": "sell"}
    return sent(1, name, symbol=name, **order)


@pytest.mark.parametrize("seed", range(60))
def test_the_same_trades_make_the_same_money_as_the_backtester(seed) -> None:
    """One long and two shorts, valued by both every day until one of them ends it."""
    market, theirs = paths(seed), their_book(paths(seed))
    ours = DayBook(cash=D(100_000), margin=RULES)
    ours.settle(our_session(market, 0))
    theirs.day(day(0), 0, None, False, None)
    first = random.Random(seed).choice([-0.4, -0.7])
    for name, part in {"ACME": first, "BOLT": -0.3, "CORK": 0.6}.items():
        ours.send(opening_order(name, part, market[0, name][0][0]))
    for number in range(1, 16):
        ours.settle(our_session(market, number))
        theirs.day(day(number), 1, None, False, None)
        if number == 1:
            assert len(ours.fills) == 3
            for fill in ours.fills:
                amount = float(abs(fill.quantity)) * market[1, fill.instrument][0][0]
                trade = theirs.short if fill.quantity < 0 else theirs.buy
                trade(fill.instrument, amount, day(1))
        assert float(ours.equity) == pytest.approx(theirs.equity, abs=0.02), number
        assert (ours.ended_on is None) == (theirs.series.ended_on is None)
        if ours.ended_on is not None:
            break
    assert len(ours.forced) == (theirs.series.forced_covers > 0)


def test_the_paths_hold_forced_covers_and_ends() -> None:
    """So that the comparison above has something to compare."""
    seen = {"forced": 0, "ended": 0}
    for seed in range(60):
        market = paths(seed)
        found = DayBook(cash=D(100_000), margin=RULES)
        found.settle(session(0, ACME=flat(market[0, "ACME"][0][0], **COST)))
        size = int(90_000 / market[0, "ACME"][0][0])
        price = market[0, "ACME"][0][0]
        order = {"quantity": size, "limit": price, "stop": price * 1e6}
        found.send(sent(1, "e", side="sell", **order))
        for number in range(1, 16):
            prices, split, _ = market[number, "ACME"]
            bars = bar(*map(str, prices), split=str(split), **COST)
            found.settle(session(number, ACME=bars))
        seen["forced"] += bool(found.forced)
        seen["ended"] += found.ended_on is not None
    assert seen["forced"] > 10 and seen["ended"] >= 1
