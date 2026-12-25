"""Sessions and orders for the day book, one calendar day apart."""

from datetime import UTC, date, datetime, timedelta

from quantflux_exec.daybook import DayBar, Sent, Session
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


def flat(price, **more) -> DayBar:
    return bar(price, price, price, price, **more)


def order(
    kind="entry", quantity=10, limit=None, stop=None, symbol="ACME", side=None
) -> Order:
    usual, effect = ("buy", "open") if kind == "entry" else ("sell", "close")
    leg = Leg(asset_class="stock", side=side or usual, effect=effect)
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
