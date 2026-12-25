"""Random option orders against payoffs worked out by brute force."""

import random
from decimal import Decimal
from itertools import chain, combinations

import pytest
from exec_fixtures import LIMITS, Clock, context, key, position
from payoff_oracle import (
    CHAIN,
    FAR,
    MARKET,
    STRIKES,
    as_order,
    cost,
    naked_calls,
    pays,
    puts_owe,
)

from quantflux_exec import gate, options
from quantflux_exec.broker import OrderRefused, SimBroker
from quantflux_exec.models import OpenOrder

ALL = Decimal(100)
WIDE = LIMITS.model_copy(
    update={
        "options": LIMITS.options.model_copy(
            update={"max_premium_per_trade_pct": ALL, "max_premium_total_pct": ALL}
        )
    }
)
CHECKS = (
    gate.check_options_defined_risk,
    gate.check_options_size,
    gate.check_option_quotes,
)


def a_book(draw: random.Random) -> list[tuple]:
    held = [
        (o, draw.choice((-2, -1, 1, 2))) for o in draw.sample(CHAIN, draw.randint(0, 3))
    ]
    shares = draw.choice((0, 0, 100, 200, -100))
    return [*held, (None, shares)] if shares else held


def an_entry(draw: random.Random) -> list[tuple]:
    """One leg or two of one expiry, bought or sold, or shares."""
    if draw.random() < 0.2:
        return [(None, draw.choice((100, -100)))]
    one = draw.choice(CHAIN)
    if draw.random() < 0.6:
        return [(one, draw.choice((-1, 1)))]
    rest = [o for o in CHAIN if o.expiry == one.expiry and o != one]
    legs = [(one, 1), (draw.choice(rest), draw.choice((-1, -1, 1)))]
    return legs if cost(legs) else an_entry(draw)


def closing(draw: random.Random, held: list[tuple]) -> list[tuple]:
    option, quantity = draw.choice(held)
    return [(option, -quantity)]


def fills_of(resting: list[tuple]):
    """Every set of the resting orders that can fill."""
    sizes = range(len(resting) + 1)
    return chain.from_iterable(combinations(resting, size) for size in sizes)


def world(held, resting, cash):
    positions = [
        position(
            quantity,
            option,
            price=str(MARKET[key(option)].price),
            delta=None if option is None else str(MARKET[key(option)].delta),
        )
        for option, quantity in held
    ]
    waits = tuple(
        OpenOrder(
            broker="alpaca",
            broker_order_id=str(number),
            remaining={key(option): Decimal(quantity)},
            attached=False,
        )
        for number, (option, quantity) in enumerate(resting)
    )
    return context(*positions, quotes=MARKET, cash=cash, limits=WIDE, open_orders=waits)


def passes(item, ctx) -> bool:
    return all(check(item, ctx).status != "fail" for check in CHECKS)


def test_no_order_leaves_a_sold_call_uncovered() -> None:
    draw, passed = random.Random(7), 0
    for _ in range(3000):
        held = a_book(draw)
        resting = [(o, -q) for o, q in draw.sample(held, min(len(held), 2))]
        purpose = draw.choice(("entry", "exit", "flatten")) if held else "entry"
        legs = an_entry(draw) if purpose == "entry" else closing(draw, held)
        if not passes(as_order(legs, purpose=purpose), world(held, resting, 50_000)):
            continue
        passed += 1
        # A flatten takes what rests on its stock back before it goes.
        sets = [()] if purpose == "flatten" else list(fills_of(resting))
        before = max(naked_calls([*held, *some]) for some in sets)
        after = max(naked_calls([*held, *some, *legs]) for some in sets)
        assert after <= before, (purpose, held, resting, legs)
    assert passed > 1000


def test_the_worst_loss_and_the_cash_of_an_entry() -> None:
    draw, seen, covered = random.Random(8), 0, 0
    for _ in range(3000):
        held, cash = a_book(draw), draw.choice((2000, 12_000, 50_000))
        legs = an_entry(draw)
        item = as_order(legs)
        if legs[0][0] is None or not passes(item, world(held, [], cash)):
            continue
        paid = cost(legs) * 100
        worst = max(Decimal(0), paid - min(pays(legs, s) for s in (0, *STRIKES, FAR)))
        sold_call = len(legs) == 1 and legs[0][1] < 0 and legs[0][0].right == "call"
        covered += sold_call
        assert gate.max_loss(item) == (None if sold_call else worst), legs
        # The gate counts whole strikes. The broker keeps what lies between two, below.
        if not any(o and o.right == "put" and q > 0 for o, q in [*held, *legs]):
            owed, owes = puts_owe(held), puts_owe([*held, *legs])
            assert owes <= owed or owes <= cash - paid, (held, legs)
        seen += 1
    assert seen > 800 and covered > 20


def state(broker: SimBroker) -> tuple[Decimal, list[tuple]]:
    """Cash and book once every order that waits has filled at its limit."""
    cash = broker.cash
    book = [(options.read_key(k)[1], h.quantity) for k, h in broker.holdings.items()]
    for item in broker.open_orders.values():
        first, several = item.legs[0], len(item.legs) > 1
        units = 100 if first.option else 1
        cash -= (
            (1 if several else first.sign) * item.limit_price * item.quantity * units
        )
        book += [
            (leg.option, leg.sign * leg.ratio * item.quantity) for leg in item.legs
        ]
    return cash, book


def send_at_random(broker: SimBroker, draw: random.Random, day) -> bool:
    """Send an entry that fills at once or waits, asking first as the gateway does.

    Returns whether it was an option order, and taken."""
    legs = an_entry(draw)
    if legs[0] == (None, -100):
        return False
    away = Decimal(draw.choice(("0.5", "0.5", "-0.5")))
    buys = len(legs) > 1 or legs[0][1] > 0
    price = cost(legs) if len(legs) > 1 else MARKET[key(legs[0][0])].price
    limit = price + (away if buys else -away)
    if limit == 0:
        return False
    item = as_order(legs, limit)
    if broker.refusal(item):
        return False
    try:
        broker.submit(item, "random", day)
    except OrderRefused:
        return False
    return legs[0][0] is not None


@pytest.mark.parametrize("seed", range(4))
def test_the_simulator_never_promises_cash_twice(seed: int) -> None:
    draw, taken = random.Random(seed), 0
    for _ in range(150):
        clock, cash = Clock(), draw.choice((1500, 4000, 12_000, 30_000))
        broker = SimBroker(Decimal(cash), dict(MARKET), clock=clock)
        for _ in range(draw.randint(2, 7)):
            if not send_at_random(broker, draw, clock().date()):
                continue
            taken += 1
            left, book = state(broker)
            assert left >= puts_owe(book), book
            shares = sum(quantity for option, quantity in book if option is None)
            for spot in (0, *STRIKES, FAR):
                assert left + shares * spot + pays(book, spot) >= 0, (spot, book)
    assert taken > 100
