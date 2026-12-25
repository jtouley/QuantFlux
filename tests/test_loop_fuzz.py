"""Wild markets: what must hold on every evening of every one of them."""

import random

import pytest
from loop_fixtures import DAYS, NAMES, START, Bar, House, market, ranked, threshold

from quantflux_exec.daybroker import book_of
from quantflux_research.calendar import EXCHANGE

RATIOS = (2.0, 3.0, 1.5, 0.1, 1 / 3, 7.0, 0.05)


def wild(seed: int):
    """Five per cent a day, splits either way, and days without a price."""
    rng, prices = random.Random(seed), market(seed, move=0.05)
    for name in NAMES:
        on, ratio = DAYS[rng.randrange(START + 2, START + 18)], rng.choice(RATIOS)
        for day in DAYS[DAYS.index(on) :]:
            old = [max(0.02, round(v / ratio, 2)) for v in prices[name][day][:4]]
            bar = Bar(old[0], max(old), min(old), old[3])
            prices[name][day] = bar._replace(split=ratio if day == on else 1.0)
        for day in DAYS[START:]:
            if day != on and rng.random() < 0.06:
                del prices[name][day]
    return prices


def sound(book, prices) -> None:
    assert book.cash >= 0
    for fill in book.fills:
        bar = prices[fill.instrument].get(fill.filled_at.astimezone(EXCHANGE).date())
        if bar and not fill.fill_id.startswith("gone"):
            slack = 0.006 + 0.004 * bar.high  # the cost, and rounding
            assert bar.low - slack <= fill.price <= bar.high + slack, fill
    for name, holding in book.held.items():
        stops = sum(i.quantity for i in book.open("stop") if i.symbol == name)
        assert holding.quantity > 0
        assert stops in (0, holding.quantity)


@pytest.mark.parametrize("seed", range(10))
def test_wild_markets(tmp_path, monkeypatch, seed) -> None:
    rng, prices = random.Random(seed), wild(seed)
    dip = threshold(
        fall_pct=4,
        stop_pct=rng.choice([3, 8]),
        target_pct=rng.choice([4, 10]),
        max_adds=rng.choice([1, 3]),
        max_days=rng.choice([None, 6]),
        max_held=3,
    )
    signal = {"feature": "reversal", "params": {"days": 5}, "count": 2}
    home = House(
        tmp_path / "lake",
        monkeypatch,
        prices,
        dip=dip,
        swap=ranked(rebalance="daily", signal=signal),
    )
    for day in DAYS[START : START + 20]:
        for found in home.evening(day):
            assert found.state in ("traded", "idle"), (day, found)
            assert not found.refused, (day, found)
    assert len(book_of(home.ledger("dip")).fills) > 3
    for name in ("dip", "swap"):
        sound(book_of(home.ledger(name)), prices)
