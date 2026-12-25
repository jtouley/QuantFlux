"""The parts of Alpaca's answers this gateway reads, and nothing else.

Every shape is here, so that a recording from a real paper account can be checked
against them in one place (`check_recording`). They follow Alpaca's published
API reference; docs/alpaca-paper.md lists the pages and the date they were read.

A field without a default must be present. One that is missing, null or malformed
is an error, never a zero. The error names fields and never repeats a value: an
answer holds account numbers, and its text is data.
"""

import json
import re
from collections.abc import Mapping
from datetime import date
from datetime import date as date_type
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    model_validator,
)

from quantflux_exec.broker import BrokerError

_NUMBER = re.compile(r"-?\d+(\.\d+)?", re.ASCII)


def _exact(value: Any) -> Any:
    """Numbers come as decimal strings, or as JSON numbers read into Decimal."""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return Decimal(value)
    if isinstance(value, str) and _NUMBER.fullmatch(value):
        return Decimal(value)
    raise ValueError("not a plain number")


Number = Annotated[Decimal, BeforeValidator(_exact), Field(allow_inf_nan=False)]
Above = Annotated[Number, Field(gt=0)]
AtLeastZero = Annotated[Number, Field(ge=0)]
Uuid = Annotated[
    str,
    Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"),
]


class Shape(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class Account(Shape):
    """GET /v2/account."""

    id: Uuid
    account_number: Annotated[str, Field(min_length=4)]
    status: str
    currency: str
    equity: Number
    cash: Number
    # Only entries need these two. Without them the daily-loss check fails.
    last_equity: Number | None = None
    balance_asof: date | None = None
    maintenance_margin: AtLeastZero
    non_marginable_buying_power: Number
    # Without these two a short is refused, and without the third any entry.
    shorting_enabled: StrictBool | None = None
    multiplier: Number | None = None
    short_market_value: Number | None = None
    # Which option orders the account may send. Without it none.
    options_trading_level: int | None = None
    account_blocked: StrictBool
    trading_blocked: StrictBool
    trade_suspended_by_user: StrictBool


class Holding(Shape):
    """One item of GET /v2/positions."""

    asset_class: str
    symbol: str
    side: str
    qty: Number
    # Shares no open order has reserved.
    qty_available: Number
    cost_basis: Number
    # An option nobody quotes can come without one.
    current_price: AtLeastZero | None = None


class OrderStub(Shape):
    """What cancelling needs to know of an order, whatever it trades."""

    id: Uuid
    status: str
    group_id: str | None = None
    group_role: str | None = None
    # "mleg" for an order of several options. Its legs are parts of it.
    order_class: str | None = None
    symbol: str | None = None
    side: str | None = None
    stop_price: Number | None = None
    legs: tuple["OrderStub", ...] | None = None


class PlacedOrder(OrderStub):
    """An order, from any of the /v2/orders calls."""

    client_order_id: str
    asset_class: str | None
    symbol: str | None
    side: str | None
    # Null for an order given in dollars.
    qty: Above | None
    filled_qty: AtLeastZero
    # Below zero only for several options at once: a credit.
    limit_price: Number | None
    stop_price: Above | None
    submitted_at: AwareDatetime
    replaces: str | None = None
    legs: tuple["PlacedOrder", ...] | None = None

    @model_validator(mode="after")
    def only_spreads_pay(self) -> "PlacedOrder":
        price = self.limit_price
        if price is not None and price <= 0 and self.order_class != "mleg":
            raise ValueError("a limit price that is not above zero")
        return self


class Execution(Shape):
    """One item of GET /v2/account/activities/FILL."""

    activity_type: Literal["FILL"]
    id: Annotated[str, Field(pattern=r"^[0-9]{17}::[0-9a-f-]{36}$")]
    order_id: Uuid
    # A stock, or an option as the exchanges write it.
    symbol: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9./-]{0,20}$")]
    side: Literal["buy", "sell", "sell_short"]
    qty: Above
    price: Above
    transaction_time: AwareDatetime


def _day(value: Any) -> Any:
    """The day of a date, which the reference calls a date-time and shows as a date."""
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T.+", value):
        return value[:10]
    return value


class OtherActivity(Shape):
    """One item of GET /v2/account/activities that is not a fill.

    The reference gives `qty` for dividends only, and Alpaca's examples of the same
    entries elsewhere give it for splits and name changes too, signed. So every field
    may be missing, and an entry that lacks one is not followed.
    """

    activity_type: str
    id: str
    activity_sub_type: str | None = None
    status: str | None = None
    symbol: str | None = None
    qty: Number | None = None
    # What an exercise or an assignment paid for its shares, signed.
    net_amount: Number | None = None
    # When it takes effect.
    date: Annotated[date_type | None, BeforeValidator(_day)] = None


class Asset(Shape):
    """GET /v2/assets/{symbol}."""

    asset_class: str = Field(alias="class")
    symbol: str
    status: str
    tradable: StrictBool
    fractionable: StrictBool
    shortable: StrictBool
    # Alpaca leaves it out for anything that is not a US stock.
    borrow_status: str | None = None
    # Its listing name, which says how leveraged a fund is.
    name: str | None = None


class MarketClock(Shape):
    """GET /v2/clock."""

    timestamp: AwareDatetime
    is_open: StrictBool


class MarketDay(Shape):
    """One item of GET /v2/calendar."""

    date: date


class LastTrade(Shape):
    """One trade of GET /v2/stocks/trades/latest on the market data host."""

    p: Above
    t: AwareDatetime
    # Set when the exchange cancelled or corrected the trade.
    u: str | None = None


class LastTrades(Shape):
    # Left unread here: one malformed trade must not hide the others.
    trades: dict[str, Any]
    currency: str | None = None


class OptionQuote(Shape):
    """The best bid and ask of one contract, in a snapshot."""

    bp: AtLeastZero
    ap: AtLeastZero
    t: AwareDatetime


class Greeks(Shape):
    delta: Number


class OptionSnapshot(Shape):
    """One contract of GET /v1beta1/options/snapshots on the market data host."""

    latest_quote: OptionQuote = Field(alias="latestQuote")
    greeks: Greeks | None = None


class OptionSnapshots(Shape):
    # Left unread here, as with trades.
    snapshots: dict[str, Any]


class Deliverable(Shape):
    type: str
    symbol: str
    amount: Number


class Contract(Shape):
    """GET /v2/options/contracts/{symbol}."""

    symbol: str
    status: str
    tradable: StrictBool
    root_symbol: str
    underlying_symbol: str
    size: Number
    multiplier: Number
    # Left out unless it is asked for. What it delivers is then in the two above.
    deliverables: tuple[Deliverable, ...] | None = None


def read_json(body: bytes) -> Any:
    """Parse a body with exact decimals. Raises ValueError on anything malformed."""

    def refuse(name: str) -> None:
        raise ValueError(f"{name} is not a number")

    return json.loads(body, parse_float=Decimal, parse_constant=refuse)


def read[ShapeT: Shape](shape: type[ShapeT], value: Any) -> ShapeT:
    """One answer in its shape, or an error that names the fields that are wrong."""
    try:
        return shape.model_validate(value)
    except ValidationError as exc:
        problems = [
            # A name in the location can be the broker's own text: keep ours only.
            ".".join(
                str(part)
                for part in error["loc"]
                if isinstance(part, int) or part in _FIELDS
            )
            + f" ({error['type']})"
            for error in exc.errors(include_input=False, include_url=False)
        ]
    raise BrokerError(
        f"Alpaca's {shape.__name__} answer is not as documented: "
        + ", ".join(problems[:8])
    )


def read_list[ShapeT: Shape](shape: type[ShapeT], value: Any) -> list[ShapeT]:
    if not isinstance(value, list):
        raise BrokerError(f"Alpaca's {shape.__name__} answer is not a list")
    return [read(shape, item) for item in value]


SHAPES: Mapping[str, type[Shape]] = {
    "/v2/account": Account,
    "/v2/positions": Holding,
    "/v2/orders": PlacedOrder,
    "/v2/account/activities": Execution,
    "/v2/assets": Asset,
    "/v2/clock": MarketClock,
    "/v2/calendar": MarketDay,
    "/v2/stocks/trades/latest": LastTrades,
    "/v1beta1/options/snapshots": OptionSnapshots,
    "/v2/options/contracts": Contract,
}
_FIELDS = frozenset(
    field.alias or name
    for shape in SHAPES.values()
    for name, field in shape.model_fields.items()
) | {"p", "t", "u", "bp", "ap", "delta", "latestQuote", "greeks", "type", "amount"}


def check_recording(endpoint: str, body: bytes) -> int:
    """Check a body recorded from a real account. Returns how many items it held."""
    shape, value = SHAPES[endpoint], read_json(body)
    if shape is Execution and isinstance(value, list):
        value = [item for item in value if item.get("activity_type") == "FILL"]
    items = read_list(shape, value) if isinstance(value, list) else [read(shape, value)]
    for item in items:
        if isinstance(item, LastTrades):
            for trade in item.trades.values():
                read(LastTrade, trade)
        if isinstance(item, OptionSnapshots):
            for snapshot in item.snapshots.values():
                read(OptionSnapshot, snapshot)
    return len(items)
