"""The day book against bookkeeping of its own, from its fills and the prices alone."""

import random
from decimal import Decimal as D

import pytest
from daybook_fixtures import bar, sent, session

from quantflux_exec.daybook import DayBar, DayBook
from quantflux_research.dayrun import margin_rules

RULES = margin_rules()
NAMES = ("ACME", "BETA", "CORP", "DELTA")
CENT = D("0.01")


def moved(draw: random.Random, price: D, by: float) -> D:
    step = max(0.2, draw.gauss(1, by))
    return max(D("0.05"), (price * D(str(round(step, 4)))).quantize(D("0.0001")))


def a_bar(draw: random.Random, last: D) -> DayBar:
    """The next day of a stock, now and then with a split or a dividend."""
    split = draw.choice((D(2), D("0.5"), D("1.5"))) if draw.random() < 0.03 else D(1)
    opened = moved(draw, last / split, 0.04)
    close = moved(draw, opened, 0.06)
    ends = [opened, close, moved(draw, opened, 0.04), moved(draw, close, 0.04)]
    paid = (opened / 50).quantize(CENT) if draw.random() < 0.03 else D(0)
    more = {"split": split, "dividend": paid, "cost_bps": D(draw.choice((5, 20)))}
    return bar(opened, max(ends), min(ends), close, **more)


def an_entry(draw: random.Random, n: int, name: str, price: D, worth: D):
    sign, side = draw.choice(((1, "buy"), (-1, "sell")))
    limit = (price * (1 + sign * CENT)).quantize(CENT)
    away = D(draw.choice(("0.05", "0.2", "0.6")))
    stop = (limit * (1 - sign * away)).quantize(CENT)
    size = (
        int(worth * D(draw.choice(("0.2", "0.5", "0.9"))) / limit) if limit >= 1 else 0
    )
    if size < 1:
        return None
    fields = {"side": side, "quantity": size, "limit": limit, "stop": stop}
    return sent(n, f"{n}-{name}", symbol=name, **fields)


def expected(book: DayBook, bars: dict[str, DayBar], prices: dict[str, D]):
    """What a day does to cash and shares before anything trades: a night's borrow fee
    on what was short, dividends to who held them, and splits."""
    held = {name: item.quantity for name, item in book.held.items()}
    short = -sum(size * prices[name] for name, size in held.items() if size < 0)
    cash = book.cash - short * RULES.fee
    for name in held.keys() & bars.keys():
        cash += held[name] * bars[name].dividend
        held[name] *= bars[name].split
    return cash, held


def check_day(book: DayBook, bars, cash: D, held: dict[str, D], fills) -> None:
    for fill in fills:
        cash -= fill.quantity * fill.price
        held[fill.instrument] = held.get(fill.instrument, D(0)) + fill.quantity
        if fill.instrument in bars:
            day = bars[fill.instrument]
            half = day.cost_bps / 10_000
            assert day.low * (1 - half) - CENT <= fill.price
            assert fill.price <= day.high * (1 + half) + CENT
    assert abs(cash - book.cash) < D("1e-6")
    for name, size in held.items():
        now = book.held[name].quantity if name in book.held else D(0)
        assert abs(size - now) < D("1e-9"), name
    for name, item in book.held.items():
        stops = [o.quantity for o in book.open("stop") if o.symbol == name]
        assert item.quantity > 0 or sum(map(abs, stops)) >= -item.quantity, name


@pytest.mark.parametrize("seed", range(12))
def test_cash_and_shares_follow_from_the_fills(seed: int) -> None:
    draw = random.Random(seed)
    book = DayBook(cash=D(100_000), margin=RULES)
    prices = {name: D(draw.randint(4, 200)) for name in NAMES}
    for n in range(60):
        bars = {k: a_bar(draw, prices[k]) for k in NAMES if draw.random() > 0.03}
        cash, held = expected(book, bars, prices) if n else (book.cash, {})
        done = len(book.fills)
        book.settle(session(n, **bars))
        if book.ended_on is not None:
            break
        check_day(book, bars, cash, held, book.fills[done:])
        prices |= {name: day.close for name, day in bars.items()}
        for name in bars:
            if draw.random() < 0.35:
                item = an_entry(draw, n + 1, name, prices[name], book.equity)
                if item is not None:
                    book.send(item)
    assert len(book.fills) > 10
