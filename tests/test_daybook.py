"""The day book: what fills, when, at what price, and what a split does to it all."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from quantflux_exec.daybook import DayBar, DayBook, Sent, Session, rebuild
from quantflux_exec.models import Leg, Order

MONDAY = date(2026, 6, 1)


def day(n: int) -> date:
    return MONDAY + timedelta(days=n)


def opens(n: int) -> datetime:
    return datetime(2026, 6, 1, 13, 30, tzinfo=UTC) + timedelta(days=n)


def bar(o, h, low, c, **more) -> DayBar:
    more = {"cost_bps": 0, "next_cost_bps": 0} | more
    return DayBar(open=o, high=h, low=low, close=c, **more)


def session(n: int, **bars) -> Session:
    return Session(
        session=day(n),
        opens_at=opens(n),
        closes_at=opens(n) + timedelta(hours=6, minutes=30),
        build_id="b",
        bars=bars,
    )


def order(kind="entry", quantity=10, limit=None, stop=None, symbol="ACME") -> Order:
    side, effect = ("buy", "open") if kind == "entry" else ("sell", "close")
    leg = Leg(asset_class="stock", side=side, effect=effect)
    return Order(
        strategy_id="swing",
        account_alias="loop-paper",
        underlying=symbol,
        legs=(leg,),
        quantity=quantity,
        order_type="market" if kind == "flatten" else "limit",
        limit_price=limit,
        attached_stop=stop,
        purpose=kind,
        source="runner",
    )


def sent(n: int, name: str, late: timedelta | None = None, **fields) -> Sent:
    """An order for session n, committed the evening before it or `late` after it."""
    item = order(**fields)
    at = opens(n) - timedelta(hours=12) if late is None else opens(n) + late
    target = None if item.purpose == "exit" else day(n)
    return Sent(order_id=name, proposal_id=name, order=item, at=at, for_session=target)


def book(*items, cash=10_000) -> DayBook:
    """Orders and sessions, played in the order they are given."""
    found = DayBook(cash=D(cash))
    found.settle(session(0, ACME=bar(100, 100, 100, 100)))
    for item in items:
        found.send(item) if isinstance(item, Sent) else found.settle(item)
    return found


def prices(found: DayBook) -> list[D]:
    return [fill.price for fill in found.fills]


ENTRY = {"limit": 101, "stop": 90}


@pytest.mark.parametrize(
    ("ohlc", "paid"),
    [
        ((99, 105, 98, 104), [99]),  # at the open, under the limit
        ((103, 105, 100, 104), [101]),  # it came down to the limit
        ((103, 105, 102, 104), []),  # it never did: missed
        ((99, 105, 89, 95), [99, 90]),  # bought and stopped out the same day
        ((103, 105, 89, 95), [101, 90]),  # the same, bought during the day
        ((85, 95, 84, 95), [85, 85]),
    ],
)
def test_an_entry(ohlc, paid) -> None:
    found = book(sent(1, "e", **ENTRY), session(1, ACME=bar(*ohlc)))
    assert prices(found) == [D(p) for p in paid]
    assert found.open("entry") == []


def held(*rest, target=120, stop=90) -> DayBook:
    """Ten shares bought at 100, with a stop, and a target from the next evening on."""
    return book(
        sent(1, "e", limit=101, stop=stop),
        session(1, ACME=bar(100, 100, 100, 100)),
        sent(2, "t", kind="exit", limit=target),
        *rest,
    )


@pytest.mark.parametrize(
    ("ohlc", "paid"),
    [
        ((100, 110, 95, 105), []),
        ((100, 110, 88, 105), [90]),  # the stop
        ((85, 95, 80, 90), [85]),  # a gap past the stop fills at the open
        ((100, 125, 95, 105), [120]),  # the target
        ((130, 135, 125, 126), [130]),  # a gap past the target too
        ((100, 125, 88, 105), [90]),  # both in one day: the stop came first
    ],
)
def test_a_stop_and_a_target(ohlc, paid) -> None:
    found = held(session(2, ACME=bar(*ohlc)))
    assert prices(found)[1:] == [D(p) for p in paid]
    left = found.held.get("ACME")
    assert (left is None) == bool(paid)
    assert found.open() == [] if paid else len(found.open()) == 2


def test_a_target_never_fills_on_the_day_it_is_sent_for_an_entry_of_that_day() -> None:
    found = book(sent(1, "e", **ENTRY), session(1, ACME=bar(100, 200, 99, 150)))
    assert prices(found) == [100]


@pytest.mark.parametrize(
    "late", [timedelta(0), timedelta(minutes=1), timedelta(days=1)]
)
@pytest.mark.parametrize("kind", ["entry", "flatten"])
def test_late_means_missed_for_good(late, kind) -> None:
    fields = ENTRY if kind == "entry" else {}
    items = [sent(2, "x", late, kind=kind, **fields)]
    start = [] if kind == "entry" else [sent(1, "e", limit=101)]
    days = [session(n, ACME=bar(100, 100, 100, 100)) for n in range(4)]
    found = rebuild(D(10_000), [*start, *items], [], days)
    assert len(found.fills) == len(start)
    assert found.orders["x"].status == "cancelled"


def test_an_order_is_for_its_own_session_only() -> None:
    """Friday's order for Monday does not fill on Tuesday when Monday had no price."""
    found = book(
        sent(1, "e", **ENTRY), session(1), session(2, ACME=bar(100, 101, 99, 100))
    )
    assert found.fills == []


def test_a_flatten_goes_at_the_open_before_the_stop() -> None:
    found = held(sent(2, "f", kind="flatten"), session(2, ACME=bar(95, 125, 80, 100)))
    assert prices(found) == [100, 95]
    assert found.held == {} and found.open() == []


def test_costs_are_in_the_price_and_the_cash() -> None:
    found = book(
        sent(1, "e", limit=101),
        session(1, ACME=bar(100, 100, 100, 100, cost_bps=10, next_cost_bps=90)),
    )
    assert prices(found) == [D("100.1")]
    assert found.cash == D(10_000) - D("1001")
    assert found.marks[day(1)] == D(10_000) - D(1)


def test_a_stock_nobody_knows_the_cost_of_is_not_bought_and_can_be_sold() -> None:
    unknown = {"cost_bps": None, "next_cost_bps": None}
    found = DayBook(cash=D(10_000))
    found.send(sent(1, "e", limit=101))
    found.settle(session(1, ACME=bar(100, 100, 100, 100, **unknown)))
    assert found.fills == [] and found.orders["e"].status == "rejected"
    found = book(
        sent(1, "e", limit=101),
        session(1, ACME=bar(100, 100, 100, 100, cost_bps=0, next_cost_bps=50)),
        sent(2, "f", kind="flatten"),
        session(2, ACME=bar(100, 100, 100, 100, **unknown)),
    )
    assert prices(found) == [100, D("99.5")]


def test_a_ticker_that_passes_on_ends_what_was_held_and_ordered() -> None:
    other = bar(5, 200, 4, 150, new_series=True)
    found = held(sent(2, "e2", limit=101), session(2, ACME=other))
    assert prices(found) == [100, 100] and found.held == {} and found.open() == []


def test_money_that_is_not_there_buys_nothing() -> None:
    found = book(
        sent(1, "e", quantity=101, limit=101), session(1, ACME=bar(100, 100, 100, 100))
    )
    assert found.fills == [] and found.orders["e"].status == "rejected"


def test_a_split_and_a_dividend_change_no_value() -> None:
    found = held(session(2, ACME=bar(25, 25, 25, 25, split=4, dividend=D("0.5"))))
    assert found.held["ACME"].quantity == 40
    assert found.held["ACME"].average == 25
    stop, target = (item for item in found.open())
    assert (stop.quantity, stop.price) == (40, D("22.5"))
    assert (target.quantity, target.price) == (40, 30)
    assert found.equity == D(10_000) + 10 * D("0.5")
    assert [change.kind for change in found.changes] == ["split"]


def test_a_split_on_the_entrys_own_morning() -> None:
    found = book(sent(1, "e", **ENTRY), session(1, ACME=bar(25, 26, 24, 25, split=4)))
    assert found.held["ACME"].quantity == 40 and prices(found) == [25]
    assert found.open("stop")[0].price == D("22.5")


def test_a_stock_with_no_price_keeps_its_last_close_and_then_goes() -> None:
    found = held(*(session(n) for n in range(2, 6)))
    assert found.equity == D(10_000) and len(found.fills) == 1
    found.settle(session(6))
    assert found.held == {} and prices(found)[-1] == 100


def test_each_entry_has_a_stop_of_its_own() -> None:
    found = held(
        sent(2, "e2", limit=101, stop=95), session(2, ACME=bar(100, 110, 94, 100))
    )
    # The second entry's stop at 95 went, the first one's at 90 stands.
    assert found.held["ACME"].quantity == 10
    assert [item.price for item in found.open("stop")] == [90]


def test_a_session_is_settled_once_and_in_order() -> None:
    found = held(session(2, ACME=bar(100, 100, 100, 100)))
    for number in (2, 1):
        with pytest.raises(ValueError, match="once, in order"):
            found.settle(session(number, ACME=bar(100, 100, 100, 100)))


@pytest.mark.parametrize(
    "bad",
    [
        {"kind": "entry", "limit": 101, "symbol": "ACME"},
        {"kind": "flatten"},
    ],
)
def test_an_entry_or_a_flatten_names_its_session(bad) -> None:
    item = sent(1, "x", **bad).model_copy(update={"for_session": None})
    with pytest.raises(ValueError, match="names the session"):
        book().send(item)
    first = sent(1, "x", **bad)
    found = book(first)
    with pytest.raises(ValueError, match="already"):
        found.send(first)


def test_an_add_takes_the_target_of_the_smaller_position_away() -> None:
    """Both on one day once left the sold shares' stop to sell the new ones."""
    found = held(
        sent(2, "e2", limit=101, stop=85), session(2, ACME=bar(100, 125, 95, 105))
    )
    assert found.held["ACME"].quantity == 20 and found.open("target") == []
    assert sum(item.quantity for item in found.open("stop")) == 20
