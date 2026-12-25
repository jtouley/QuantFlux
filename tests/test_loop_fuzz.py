"""Wild markets: what must hold on every evening of every one of them."""

import random

import pytest
from loop_fixtures import DAYS, START, Bar, House, market, ranked, shorts, threshold

from quantflux_exec.daybroker import book_of
from quantflux_research.calendar import EXCHANGE

RATIOS = (2.0, 3.0, 1.5, 1.1, 0.1, 1 / 3, 1 / 7, 7.0, 0.05)


def split(bars, on: int, ratio: float) -> None:
    """Every price from one session on, in shares split that morning."""
    for at in range(on, len(DAYS)):
        bar = bars[DAYS[at]]
        new = [max(0.02, round(value / ratio, 2)) for value in bar[:4]]
        shares = ratio if at == on else bar.split
        bars[DAYS[at]] = Bar(new[0], max(new), min(new), new[3], split=shares)


def wild(seed: int):
    """Five per cent a day, three splits each, and days without a price."""
    rng, prices = random.Random(seed), market(seed, move=0.05)
    for bars in prices.values():
        splits = rng.sample(range(START + 2, START + 18), 3)
        for on in sorted(splits):
            # High prices go down and low ones up, as companies do it.
            dear = bars[DAYS[on]].close > 50
            split(bars, on, rng.choice([r for r in RATIOS if (r > 1) == dear]))
        for at in range(START, len(DAYS)):
            if at not in splits and rng.random() < 0.06:
                del bars[DAYS[at]]
    return prices


def sound(book, prices) -> None:
    assert book.free_cash >= 0 or any(h.quantity < 0 for h in book.held.values())
    for fill in book.fills:
        bar = prices[fill.instrument].get(fill.filled_at.astimezone(EXCHANGE).date())
        if bar and not fill.fill_id.startswith("gone"):
            slack = 0.006 + 0.004 * bar.high  # the cost, and rounding
            assert bar.low - slack <= fill.price <= bar.high + slack, fill
    for name, holding in book.held.items():
        stops = sum(i.quantity for i in book.open("stop") if i.symbol == name)
        assert holding.quantity != 0
        assert stops in (0, abs(holding.quantity))
        # A short is never without the stop that the gate made it carry.
        assert stops or holding.quantity > 0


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
        both=shorts(),
    )
    for day in DAYS[START : START + 20]:
        for found in home.evening(day):
            assert found.state in ("traded", "idle"), (day, found)
            assert not found.refused, (day, found)
    assert len(book_of(home.ledger("dip")).fills) > 3
    assert any(fill.quantity < 0 for fill in book_of(home.ledger("both")).fills)
    for name in ("dip", "swap", "both"):
        sound(book_of(home.ledger(name)), prices)
        # No split makes the gateway take a stop for one left at its old price.
        readings = list(home.ledger(name).events("reading"))
        assert readings and not any(e["payload"]["without_stop"] for e in readings)
