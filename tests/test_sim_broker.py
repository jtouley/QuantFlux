"""The simulator's own bookkeeping: stops, the trading day and cost basis."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from exec_fixtures import (
    ALIAS,
    NOW,
    QUOTES,
    TODAY,
    Clock,
    build_world,
    contract,
    key,
    leg,
    move_price,
    order,
    place,
    quote,
    refusals,
)

from quantflux_exec.broker import SimBroker

SELL = order(leg("sell"), purpose="exit")
SHORT = order(leg("sell"), attached_stop=104)
COVER = order(leg("buy"), purpose="exit")


@pytest.fixture
def world(tmp_path: Path):
    return build_world(tmp_path)


def simulator(clock=lambda: NOW) -> SimBroker:
    return SimBroker(Decimal(100_000), dict(QUOTES), clock=clock)


def part(an_order, quantity: int):
    return an_order.model_copy(update={"quantity": Decimal(quantity)})


def stop_sizes(broker: SimBroker) -> list[Decimal]:
    return [broker.open_orders[item].quantity for item in sorted(broker.protective)]


@pytest.mark.parametrize(
    ("entry", "close", "through"),
    [(order(attached_stop=95), SELL, "94"), (SHORT, COVER, "105")],
)
def test_a_partial_exit_shrinks_the_attached_stop(entry, close, through) -> None:
    broker = simulator()
    broker.submit(entry, "in", TODAY)
    broker.submit(part(close, 4), "out", TODAY)
    assert stop_sizes(broker) == [6]
    broker.submit(part(close, 1), "out", TODAY)
    assert stop_sizes(broker) == [5]
    record = broker.order_history()[1]
    assert record.attached_to == broker.order_history()[0].broker_order_id
    assert {abs(size) for size in record.quantities.values()} == {5}
    move_price(broker, through)
    assert broker.holdings == {}
    assert broker.open_orders == {}


def test_stops_never_outgrow_what_is_held() -> None:
    broker = simulator()
    broker.submit(order(attached_stop=95), "a", TODAY)
    broker.submit(order(attached_stop=90), "b", TODAY)
    broker.submit(part(SELL, 5), "out", TODAY)
    # Fifteen are held, and neither stop alone sells more than that.
    assert stop_sizes(broker) == [10, 10]
    move_price(broker, "94")
    assert stop_sizes(broker) == [5]
    # Buying more does not grow a stop that belongs to an older entry.
    move_price(broker, "100")
    broker.submit(order(), "c", TODAY)
    assert stop_sizes(broker) == [5]
    move_price(broker, "89")
    assert broker.holdings["ACME"].quantity == 10
    assert broker.protective == set()


def test_a_closing_order_larger_than_the_position_never_fills() -> None:
    broker = simulator()
    assert broker.submit(SELL, "nothing held", TODAY).status == "cancelled"
    broker.submit(order(), "in", TODAY)
    away = SELL.model_copy(update={"limit_price": Decimal(101)})
    first = broker.submit(part(away, 6), "first", TODAY)
    assert broker.submit(part(away, 5), "second", TODAY).status == "cancelled"
    # A sale by hand takes shares the resting exit was meant to close.
    broker.submit(order(leg("sell"), quantity=5), "by hand", TODAY)
    move_price(broker, "102")
    assert broker.holdings["ACME"].quantity == 5
    statuses = {item.broker_order_id: item.status for item in broker.order_history()}
    assert statuses[first.broker_order_id] == "cancelled"


def test_the_day_starts_at_midnight_in_new_york() -> None:
    clock = Clock()
    clock.now = datetime(2026, 3, 4, 20, 0, tzinfo=UTC)
    broker = simulator(clock)

    def start() -> Decimal:
        return broker.book(ALIAS, TODAY).day_start_equity

    broker.submit(order(quantity=100), "in", TODAY)
    move_price(broker, "110")
    assert start() == 100_000
    # Midnight in UTC is still the same evening in New York.
    clock.now = datetime(2026, 3, 5, 4, 59, tzinfo=UTC)
    move_price(broker, "120")
    assert start() == 100_000
    # The first price of the new day is measured from the last of the old one.
    clock.now = datetime(2026, 3, 5, 5, 0, tzinfo=UTC)
    move_price(broker, "90")
    assert start() == 102_000
    assert broker.book(ALIAS, TODAY).equity == 99_000
    # Days with no call roll once, and a clock that steps back does not roll.
    clock.now = datetime(2026, 3, 9, 15, 0, tzinfo=UTC)
    broker.submit(order(quantity=1, limit_price=90), "more", TODAY)
    assert start() == 99_000
    move_price(broker, "95")
    clock.now = datetime(2026, 3, 6, 15, 0, tzinfo=UTC)
    assert start() == 99_000


def test_the_daily_loss_check_measures_the_day(world) -> None:
    gateway, broker, clock, regime, _ = world
    broker.submit(order(quantity=500), "in", TODAY)
    move_price(broker, "110")
    clock.now += timedelta(days=1)
    fresh = quote("110").model_copy(update={"as_of": clock.now})
    broker.set_quote("ACME", fresh, TODAY)
    other = order(leg("sell", option=contract(110)), quantity=1, limit_price=2)
    broker.market[key(contract(110))] = quote("2", "0.25", age=-86_400)
    assert "daily_loss" not in refusals(gateway, regime, other)
    # 105,000 at the start of the day. Down 2,500 is over 2%, though still a gain
    # on the 100,000 the run began with.
    down = quote("105").model_copy(update={"as_of": clock.now})
    broker.set_quote("ACME", down, TODAY)
    assert "daily_loss" in refusals(gateway, regime, other)
    clock.now += timedelta(days=1)
    assert "daily_loss" not in refusals(gateway, regime, other)


@pytest.mark.parametrize("flip", [1, -1])
def test_a_flip_opens_the_rest_at_the_fill_price(flip) -> None:
    sides = ("sell", "buy") if flip > 0 else ("buy", "sell")
    broker = simulator()
    broker.submit(order(leg(sides[0]), quantity=4), "in", date(2026, 2, 2))
    move_price(broker, "120")
    broker.submit(order(leg(sides[1]), quantity=10, limit_price=120), "over", TODAY)
    holding = broker.holdings["ACME"]
    assert holding.quantity == 6 * flip
    assert holding.cost_basis == 720 * flip
    assert holding.opened_on == TODAY
    # Only the four it closed were a trade: short at 100, bought back at 120.
    assert len(broker.losses) == (1 if flip > 0 else 0)
    assert broker.day_trades == []
    equity = broker.book(ALIAS, TODAY).equity
    assert equity == 100_000 - 80 * flip


def test_a_flip_shrinks_the_stop_of_the_entry_that_made_it(world) -> None:
    gateway, broker, _, regime, _ = world
    broker.submit(order(leg("sell"), quantity=4), "short", date(2026, 2, 2))
    place(gateway, regime, order(attached_stop=95))
    assert broker.holdings["ACME"].quantity == 6
    assert stop_sizes(broker) == [6]
    move_price(broker, "94")
    assert broker.holdings == {}
